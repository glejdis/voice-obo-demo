"""Validates the caller's Microsoft Entra access token (the user's token for this API)."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

import jwt
from mcp.server.auth.provider import AccessToken

from .config import Settings

log = logging.getLogger("docs-mcp.auth")

# Resolves the signing key for a token. Injected so tests don't need the network.
KeyResolver = Callable[[str], Any]


def jwks_key_resolver(jwks_url: str) -> KeyResolver:
    client = jwt.PyJWKClient(jwks_url, cache_keys=True, lifespan=3600)

    def resolve(token: str) -> Any:
        return client.get_signing_key_from_jwt(token).key

    return resolve


class EntraTokenVerifier:
    """Accepts only delegated (user) tokens issued by our tenant for this API with the required scope.

    The validated token is later used as the OBO assertion, so a token that is not a user token
    for this exact API must never get past this point.
    """

    def __init__(self, settings: Settings, resolve_key: KeyResolver) -> None:
        self._settings = settings
        self._resolve_key = resolve_key

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            key = await asyncio.to_thread(self._resolve_key, token)
            claims = jwt.decode(
                token,
                key=key,
                algorithms=["RS256"],
                audience=list(self._settings.audiences),
                issuer=self._settings.issuer,
                options={"require": ["exp", "iat", "iss", "aud", "tid", "oid"]},
            )
        except Exception as error:  # signature, expiry, audience, issuer, key lookup, malformed token
            log.info("token rejected: %s", type(error).__name__)
            return None

        if claims["tid"] != self._settings.tenant_id:
            log.info("token rejected: wrong tenant")
            return None

        scopes = str(claims.get("scp", "")).split()  # `scp` exists only on delegated tokens, `roles` on app-only
        if self._settings.required_scope not in scopes:
            log.info("token rejected: missing scope %s", self._settings.required_scope)
            return None

        return AccessToken(
            token=token,
            client_id=str(claims.get("azp") or claims.get("appid") or ""),
            scopes=scopes,
            expires_at=int(claims["exp"]),
            resource=self._settings.audiences[0],
            subject=str(claims["oid"]),
            claims=claims,
        )
