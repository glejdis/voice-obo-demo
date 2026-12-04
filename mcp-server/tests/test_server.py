"""Tests for the security-critical parts: token validation and per-user results through the real MCP app."""
from __future__ import annotations

import time
import uuid

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.auth import EntraTokenVerifier
from app.config import Settings
from app.documents import UNAVAILABLE, AccessDenied, DocumentService, DocumentUnavailable, NotFound
from app.obo import OboError
from app.server import build_server

TENANT = str(uuid.uuid4())
SERVER_APP = str(uuid.uuid4())
SETTINGS = Settings(
    tenant_id=TENANT,
    server_app_id=SERVER_APP,
    storage_account="stfake",
    containers=("finance-docs", "hr-docs", "public-docs"),
)

DOCS = {
    ("finance-docs", "budget.txt"): "Q3 budget forecast: revenue 48 million",
    ("hr-docs", "salary.txt"): "Salary review: senior engineer pay band 78000 to 96000",
    ("public-docs", "handbook.txt"): "Employee handbook: core hours 10 to 15, helpdesk extension 4400",
}


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


class Signer:
    def __init__(self) -> None:
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.pem = self.private.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )

    def token(self, oid: str, **overrides) -> str:
        now = int(time.time())
        claims = {
            "iss": SETTINGS.issuer, "aud": SERVER_APP, "tid": TENANT, "oid": oid, "scp": "Documents.Read",
            "iat": now, "nbf": now, "exp": now + 600, "name": f"User {oid}", "preferred_username": f"{oid}@contoso.test",
            "azp": "client-app",
        }
        claims.update(overrides)
        claims = {k: v for k, v in claims.items() if v is not None}
        return jwt.encode(claims, self.pem, algorithm="RS256")


SIGNER = Signer()


def verifier(settings: Settings = SETTINGS, signer: Signer = SIGNER) -> EntraTokenVerifier:
    return EntraTokenVerifier(settings, lambda _token: signer.private.public_key())


class FakeStorage:
    """Plays Azure: which containers a *storage token* may read is decided here, like RBAC would."""

    def __init__(self, grants: dict[str, set[str]]) -> None:
        self.grants = grants  # storage token -> readable containers
        self.seen_tokens: list[str] = []

    async def list_blob_names(self, token: str, container: str) -> list[str]:
        self.seen_tokens.append(token)
        if container not in self.grants.get(token, set()):
            raise AccessDenied()
        return sorted(name for (c, name) in DOCS if c == container)

    async def read_text(self, token: str, container: str, name: str) -> str:
        self.seen_tokens.append(token)
        if container not in self.grants.get(token, set()):
            raise AccessDenied()
        if (container, name) not in DOCS:
            raise NotFound()
        return DOCS[(container, name)]


class FakeObo:
    """Exchanges a user assertion for a per-user storage token, like Entra OBO."""

    def __init__(self, assertions: dict[str, str]) -> None:
        self.assertions = assertions  # user assertion -> storage token
        self.calls: list[str] = []

    async def storage_token(self, user_assertion: str) -> str:
        self.calls.append(user_assertion)
        if user_assertion not in self.assertions:
            raise OboError("invalid_grant", "needs consent")
        return self.assertions[user_assertion]


# ---------------------------------------------------------------- token validation -------------------------------


@pytest.mark.anyio
async def test_valid_user_token_is_accepted_with_identity():
    token = SIGNER.token("alice")
    access = await verifier().verify_token(token)
    assert access is not None and access.subject == "alice" and "Documents.Read" in access.scopes


@pytest.mark.anyio
@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": str(uuid.uuid4())},  # token for another API
        {"iss": f"https://login.microsoftonline.com/{uuid.uuid4()}/v2.0"},  # other tenant's issuer
        {"tid": str(uuid.uuid4())},  # right issuer text, wrong tenant claim
        {"exp": int(time.time()) - 10},  # expired
        {"scp": "Other.Read"},  # missing required scope
        {"scp": None, "roles": ["Documents.Read"]},  # app-only token: no user to act on behalf of
    ],
    ids=["wrong-audience", "wrong-issuer", "wrong-tenant", "expired", "missing-scope", "app-only"],
)
async def test_invalid_tokens_are_rejected(overrides):
    assert await verifier().verify_token(SIGNER.token("alice", **overrides)) is None


@pytest.mark.anyio
async def test_token_signed_with_another_key_is_rejected():
    forged = SIGNER.token("alice")
    assert await verifier(signer=Signer()).verify_token(forged) is None


@pytest.mark.anyio
async def test_identifier_uri_audience_is_accepted():
    assert await verifier().verify_token(SIGNER.token("alice", aud=f"api://{SERVER_APP}")) is not None


# ---------------------------------------------------------------- document service ------------------------------


@pytest.mark.anyio
async def test_partial_access_only_returns_readable_sources_and_counts_the_rest():
    storage = FakeStorage({"tok": {"finance-docs", "public-docs"}})
    service = DocumentService(SETTINGS.containers, storage)

    listing = await service.list_documents("tok")
    assert set(listing.documents) == {"finance-docs", "public-docs"} and listing.restricted_sources == 1

    result = await service.search("tok", "salary pay band")  # the only match lives in the restricted HR container
    assert result.hits == [] and result.restricted_sources == 1

    result = await service.search("tok", "budget forecast revenue")
    assert [h.name for h in result.hits] == ["budget.txt"]


@pytest.mark.anyio
async def test_denied_missing_and_unknown_sources_are_indistinguishable():
    service = DocumentService(SETTINGS.containers, FakeStorage({"tok": {"public-docs"}}))
    messages = set()
    for source, name in [("hr-docs", "salary.txt"), ("public-docs", "nope.txt"), ("not-configured", "x.txt")]:
        with pytest.raises(DocumentUnavailable) as caught:
            await service.read("tok", source, name)
        messages.add(str(caught.value))
    assert len(messages) == 1


# ---------------------------------------------------------------- the real MCP app, two users --------------------


async def call_tool(client: httpx.AsyncClient, token: str | None, name: str, arguments: dict | None = None):
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}
    return await client.post("/mcp", json=body, headers=headers)


@pytest.fixture
async def mcp_client():
    alice_token, bob_token = SIGNER.token("alice"), SIGNER.token("bob")
    storage = FakeStorage({"stor-alice": {"finance-docs", "public-docs"}, "stor-bob": {"hr-docs", "public-docs"}})
    obo = FakeObo({alice_token: "stor-alice", bob_token: "stor-bob"})
    server = build_server(SETTINGS, verifier(), obo, DocumentService(SETTINGS.containers, storage))
    app = server.streamable_http_app()
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8080") as client:
            yield client, alice_token, bob_token, obo, storage


def tool_text(response: httpx.Response) -> str:
    return " ".join(part.get("text", "") for part in response.json()["result"]["content"])


@pytest.mark.anyio
async def test_two_users_get_different_answers_from_the_same_server(mcp_client):
    client, alice, bob, obo, storage = mcp_client

    alice_list = tool_text(await call_tool(client, alice, "list_documents"))
    bob_list = tool_text(await call_tool(client, bob, "list_documents"))
    assert "finance-docs" in alice_list and "hr-docs" not in alice_list
    assert "hr-docs" in bob_list and "finance-docs" not in bob_list
    assert "public-docs" in alice_list and "public-docs" in bob_list

    alice_hits = tool_text(await call_tool(client, alice, "search_documents", {"query": "budget revenue forecast"}))
    bob_hits = tool_text(await call_tool(client, bob, "search_documents", {"query": "budget revenue forecast"}))
    assert "budget.txt" in alice_hits and "budget.txt" not in bob_hits

    alice_salary = tool_text(await call_tool(client, alice, "search_documents", {"query": "salary pay band"}))
    bob_salary = tool_text(await call_tool(client, bob, "search_documents", {"query": "salary pay band"}))
    assert "salary.txt" not in alice_salary and "salary.txt" in bob_salary

    # Each call exchanged that user's own assertion, and storage only ever saw OBO tokens (never the assertion).
    assert set(obo.calls) == {alice, bob}
    assert set(storage.seen_tokens) <= {"stor-alice", "stor-bob"}


@pytest.mark.anyio
async def test_reading_a_document_the_user_cannot_access_is_an_error(mcp_client):
    client, alice, _bob, *_ = mcp_client
    response = await call_tool(client, alice, "read_document", {"source": "hr-docs", "document": "salary.txt"})
    text = tool_text(response)
    assert response.json()["result"]["isError"] is True
    assert UNAVAILABLE in text and "78000" not in text


@pytest.mark.anyio
async def test_whoami_reports_the_signed_in_user(mcp_client):
    client, alice, *_ = mcp_client
    text = tool_text(await call_tool(client, alice, "whoami"))
    assert "alice" in text and TENANT in text


@pytest.mark.anyio
@pytest.mark.parametrize("bad", [None, "garbage", SIGNER.token("alice", aud=str(uuid.uuid4()))], ids=["no-token", "garbage", "wrong-aud"])
async def test_unauthenticated_requests_never_reach_the_tools(mcp_client, bad):
    client, _alice, _bob, obo, _storage = mcp_client
    response = await call_tool(client, bad, "list_documents")
    assert response.status_code == 401 and obo.calls == []


@pytest.mark.anyio
async def test_failed_obo_is_reported_without_leaking_details(mcp_client):
    client, *_ = mcp_client
    stranger = SIGNER.token("carol")  # valid token, but the OBO exchange refuses it (e.g. no consent)
    response = await call_tool(client, stranger, "list_documents")
    assert response.json()["result"]["isError"] is True
    assert "consent" in tool_text(response).lower()
