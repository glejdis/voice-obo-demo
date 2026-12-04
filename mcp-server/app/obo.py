"""On-behalf-of token exchange: the user's token for this API -> a Storage token for the same user.

The server app authenticates to Entra with a federated credential backed by the container app's managed
identity, so there is no client secret anywhere.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Protocol

import msal
from azure.identity import ManagedIdentityCredential

from .config import Settings

log = logging.getLogger("docs-mcp.obo")


class OboError(Exception):
    """The exchange failed; `public_message` is safe to return to the caller."""

    def __init__(self, code: str, public_message: str) -> None:
        super().__init__(code)
        self.code = code
        self.public_message = public_message


class StorageTokenProvider(Protocol):
    async def storage_token(self, user_assertion: str) -> str: ...


class MsalOboTokenProvider:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._identity = ManagedIdentityCredential(client_id=settings.managed_identity_client_id or None)
        self._app = msal.ConfidentialClientApplication(
            client_id=settings.server_app_id,
            authority=f"https://login.microsoftonline.com/{settings.tenant_id}",
            client_credential={"client_assertion": self._federated_assertion},
        )

    def _federated_assertion(self) -> str:
        # Token of the managed identity for the federated-credential audience; MSAL calls this on demand.
        return self._identity.get_token("api://AzureADTokenExchange/.default").token

    async def storage_token(self, user_assertion: str) -> str:
        # MSAL caches OBO results per user assertion, so repeated tool calls don't hit Entra every time.
        result = await asyncio.to_thread(
            self._app.acquire_token_on_behalf_of,
            user_assertion=user_assertion,
            scopes=[self._settings.storage_scope],
        )
        if "access_token" in result:
            return result["access_token"]
        code = str(result.get("error", "unknown"))
        log.warning("OBO failed: %s | %s", code, str(result.get("error_description", ""))[:300])
        if code in ("interaction_required", "invalid_grant", "consent_required"):
            raise OboError(code, "Access to the document store needs the user's consent or a fresh sign-in.")
        raise OboError(code, "Could not obtain access to the document store on behalf of the user.")
