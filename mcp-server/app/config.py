"""Runtime settings, read once from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _csv(name: str, default: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in os.environ.get(name, default).split(",") if item.strip())


@dataclass(frozen=True)
class Settings:
    tenant_id: str
    server_app_id: str  # client id of the MCP server's Entra app registration (the API)
    required_scope: str = "Documents.Read"
    storage_account: str = ""
    containers: tuple[str, ...] = field(default_factory=tuple)
    # Client id of the user-assigned managed identity that backs the federated credential (no secrets).
    managed_identity_client_id: str = ""
    public_host: str = ""  # e.g. ca-docs-mcp.<env>.swedencentral.azurecontainerapps.io
    storage_scope: str = "https://storage.azure.com/user_impersonation"

    @property
    def issuer(self) -> str:
        return f"https://login.microsoftonline.com/{self.tenant_id}/v2.0"

    @property
    def jwks_url(self) -> str:
        return f"https://login.microsoftonline.com/{self.tenant_id}/discovery/v2.0/keys"

    @property
    def audiences(self) -> tuple[str, ...]:
        # v2 access tokens carry the API's client id as `aud`; accept the identifier-URI form as well.
        return (self.server_app_id, f"api://{self.server_app_id}")

    @property
    def account_url(self) -> str:
        return f"https://{self.storage_account}.blob.core.windows.net"

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            tenant_id=os.environ["TENANT_ID"],
            server_app_id=os.environ["SERVER_APP_ID"],
            required_scope=os.environ.get("REQUIRED_SCOPE", "Documents.Read"),
            storage_account=os.environ["STORAGE_ACCOUNT"],
            containers=_csv("DOCS_CONTAINERS", "finance-docs,hr-docs,public-docs"),
            managed_identity_client_id=os.environ.get("MANAGED_IDENTITY_CLIENT_ID", ""),
            public_host=os.environ.get("PUBLIC_HOST", ""),
        )
