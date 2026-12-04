"""Settings for the web UI: environment variables (App Service app settings), with ../.state.json as a local fallback."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

STATE_FILE = Path(__file__).resolve().parent.parent / ".state.json"
FOUNDRY_SCOPE = "https://ai.azure.com/.default"


def _setting(name: str, state_key: str, state: dict) -> str:
    value = os.environ.get(name) or state.get(state_key)
    if not value:
        raise RuntimeError(f"Missing setting {name}: set it as an environment variable (App Service app setting).")
    return str(value)


@dataclass(frozen=True)
class Settings:
    tenant_id: str
    client_app_id: str
    server_app_id: str
    mcp_url: str
    foundry_endpoint: str
    agent_name: str
    test_users: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    allow_localhost: bool = False

    @property
    def mcp_scope(self) -> str:
        return f"api://{self.server_app_id}/Documents.Read"

    def voice_url(self, session_id: str) -> str:
        base = self.foundry_endpoint.rstrip("/")
        base = base.replace("https://", "wss://", 1) if base.startswith("https://") else base.replace("http://", "ws://", 1)
        return f"{base}/agents/{self.agent_name}/endpoint/protocols/voice?api-version=v1&agent_session_id={session_id}"

    def origin_allowed(self, origin: str | None) -> bool:
        """Browsers always send Origin on WebSocket handshakes and POSTs; anything else is not our page."""
        if not origin:
            return False
        if origin in self.allowed_origins:
            return True
        return self.allow_localhost and urlsplit(origin).hostname in {"localhost", "127.0.0.1"}

    @classmethod
    def load(cls) -> "Settings":
        state = json.loads(STATE_FILE.read_text(encoding="utf-8-sig")) if STATE_FILE.exists() else {}
        hosted_name = os.environ.get("WEBSITE_HOSTNAME")  # set by App Service
        users = os.environ.get("TEST_USERS")
        users = state.get("testUsers", []) if users is None else users.split(",")
        origins = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()]
        if hosted_name:
            origins.append(f"https://{hosted_name}")
        return cls(
            tenant_id=_setting("TENANT_ID", "tenantId", state),
            client_app_id=_setting("CLIENT_APP_ID", "clientAppId", state),
            server_app_id=_setting("SERVER_APP_ID", "serverAppId", state),
            mcp_url=_setting("MCP_URL", "mcpUrl", state),
            foundry_endpoint=_setting("FOUNDRY_PROJECT_ENDPOINT", "foundryProjectEndpoint", state),
            agent_name=_setting("VOICE_AGENT_NAME", "voiceAgentName", state),
            test_users=tuple(u.strip() for u in users if u.strip()),
            allowed_origins=tuple(origins),
            allow_localhost=not hosted_name,
        )
