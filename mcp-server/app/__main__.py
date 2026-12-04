"""Entry point: wires the real Entra / OBO / Blob implementations and serves MCP over streamable HTTP."""
from __future__ import annotations

import logging

from .auth import EntraTokenVerifier, jwks_key_resolver
from .config import Settings
from .documents import AzureBlobBackend, DocumentService
from .obo import MsalOboTokenProvider
from .server import build_server


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("azure").setLevel(logging.WARNING)  # per-request header dumps drown out the audit lines
    settings = Settings.from_env()
    server = build_server(
        settings,
        EntraTokenVerifier(settings, jwks_key_resolver(settings.jwks_url)),
        MsalOboTokenProvider(settings),
        DocumentService(settings.containers, AzureBlobBackend(settings.account_url)),
    )
    server.run(transport="streamable-http")


if __name__ == "__main__":
    main()
