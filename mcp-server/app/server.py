"""MCP server: document tools that act as the signed-in user (OAuth on-behalf-of), for a Foundry voice agent."""
from __future__ import annotations

import logging
import os
from typing import Any

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from .config import Settings
from .documents import UNAVAILABLE, DocumentService, DocumentUnavailable
from .obo import OboError, StorageTokenProvider

log = logging.getLogger("docs-mcp")

INSTRUCTIONS = (
    "Company document tools. Everything runs with the signed-in user's own permissions: you only see documents "
    "that user may read. Use search_documents with a few keywords to answer questions, list_documents to see what "
    "is available, and read_document to read one document completely. Never guess; answer only from tool results."
)


def build_server(
    settings: Settings,
    verifier: TokenVerifier,
    storage_tokens: StorageTokenProvider,
    documents: DocumentService,
) -> FastMCP:
    allowed_hosts = ["localhost:*", "127.0.0.1:*"] + ([settings.public_host] if settings.public_host else [])
    resource_host = settings.public_host or "localhost:8080"
    scheme = "https" if settings.public_host else "http"

    mcp = FastMCP(
        "company-documents",
        instructions=INSTRUCTIONS,
        token_verifier=verifier,
        auth=AuthSettings(
            issuer_url=settings.issuer,
            resource_server_url=f"{scheme}://{resource_host}/mcp",
            required_scopes=[settings.required_scope],
            validate_token_resource=False,  # EntraTokenVerifier already enforces the audience (`aud`) itself
        ),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8080")),
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=allowed_hosts),
    )

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    def caller() -> AccessToken:
        token = get_access_token()
        if token is None:
            raise ToolError("Sign-in required.")
        return token

    async def storage_token(who: AccessToken) -> str:
        try:
            return await storage_tokens.storage_token(who.token)
        except OboError as error:
            raise ToolError(error.public_message) from error

    @mcp.tool(description="Who is the signed-in user these document tools are acting for.")
    async def whoami() -> dict[str, Any]:
        who = caller()
        claims = who.claims or {}
        return {
            "name": claims.get("name"),
            "username": claims.get("preferred_username"),
            "object_id": who.subject,
            "tenant_id": claims.get("tid"),
            "client_app": who.client_id,
            "scopes": who.scopes,
        }

    @mcp.tool(
        description=(
            "List the documents the signed-in user is allowed to see, grouped by source. "
            "Also reports how many sources are restricted for this user."
        )
    )
    async def list_documents() -> dict[str, Any]:
        who = caller()
        listing = await documents.list_documents(await storage_token(who))
        log.info("list oid=%s sources=%d restricted=%d", who.subject, len(listing.documents), listing.restricted_sources)
        return {
            "sources": [{"source": c, "documents": names} for c, names in listing.documents.items()],
            "restricted_sources": listing.restricted_sources,
            "unavailable_sources": listing.unavailable_sources,
        }

    @mcp.tool(
        description=(
            "Search the documents the signed-in user may read. Pass a few distinctive keywords, not a full sentence. "
            "Returns matching documents with a text excerpt."
        )
    )
    async def search_documents(query: str, max_results: int = 3) -> dict[str, Any]:
        who = caller()
        result = await documents.search(await storage_token(who), query, max_results)
        log.info(
            "search oid=%s hits=%d searched=%d restricted=%d",
            who.subject, len(result.hits), result.searched_sources, result.restricted_sources,
        )
        return {
            "results": [{"source": h.container, "document": h.name, "excerpt": h.snippet} for h in result.hits],
            "searched_sources": result.searched_sources,
            "restricted_sources": result.restricted_sources,
            "unavailable_sources": result.unavailable_sources,
            "note": (
                "Some sources are restricted for this user and were not searched."
                if result.restricted_sources
                else "All sources were searched."
            ),
        }

    @mcp.tool(description="Read one document completely. Use the source and document names from list_documents or search_documents.")
    async def read_document(source: str, document: str) -> dict[str, Any]:
        who = caller()
        try:
            text = await documents.read(await storage_token(who), source, document)
        except DocumentUnavailable as error:
            log.info("read oid=%s source=%s result=unavailable", who.subject, source)
            raise ToolError(str(error) or UNAVAILABLE) from error
        log.info("read oid=%s source=%s result=ok", who.subject, source)
        return {"source": source, "document": document, "content": text}

    return mcp
