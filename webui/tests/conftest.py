import os

import pytest

# The app reads its settings when it is imported, so set them first (and never use the real ones).
os.environ.pop("WEBSITE_HOSTNAME", None)
os.environ.update({
    "TENANT_ID": "11111111-1111-1111-1111-111111111111",
    "CLIENT_APP_ID": "22222222-2222-2222-2222-222222222222",
    "SERVER_APP_ID": "33333333-3333-3333-3333-333333333333",
    "MCP_URL": "https://docs.example/mcp",
    "FOUNDRY_PROJECT_ENDPOINT": "https://acct.services.ai.azure.com/api/projects/proj",
    "VOICE_AGENT_NAME": "docs-agent",
    "TEST_USERS": "amber@example.com,billie@example.com",
})


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    return "asyncio"
