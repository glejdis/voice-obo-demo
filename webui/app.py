"""Web UI and voice relay for the document voice agent. Runs locally or on Azure App Service.

The browser signs the user in (MSAL.js) and sends the user's own access tokens when a voice session starts. This relay
opens the Foundry voice WebSocket with the headers a browser cannot set, hands the user's document-server token to the
voice session, and passes audio and events along. It stores nothing and holds no credentials of its own.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import threading
import uuid
import webbrowser
from pathlib import Path
from typing import Any

import httpx
import uvicorn
import websockets
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from starlette.applications import Starlette
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

from settings import FOUNDRY_SCOPE, Settings
from voice_relay import VoiceRelay

log = logging.getLogger("voice-ui")

STATIC = Path(__file__).resolve().parent / "static"
STARTUP_TIMEOUT = 45
MAX_TOKEN_LENGTH = 16_384
TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}$")
HOST_PATTERN = re.compile(r"^[A-Za-z0-9.-]+(:\d{1,5})?$")
FOUNDRY_FAILURES = {
    401: "Foundry rejected the sign-in token. Sign in again.",
    403: "This user may not talk to the voice agent (needs the 'Foundry Agent Consumer' role on the Foundry project).",
    404: "The voice agent was not found. Check that it is deployed.",
}


class StartupTimeout(Exception):
    pass


def valid_token(value: Any) -> bool:
    return isinstance(value, str) and len(value) <= MAX_TOKEN_LENGTH and bool(TOKEN_PATTERN.match(value))


class SecurityHeaders:
    """Adds a strict Content-Security-Policy and friends to every HTTP response."""

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self.hosted = not settings.allow_localhost

    def policy(self, host: str) -> str:
        connect = ["'self'", "https://login.microsoftonline.com"]
        if HOST_PATTERN.match(host):
            connect.append(f"{'wss' if self.hosted else 'ws'}://{host}")
        return "; ".join([
            "default-src 'self'",
            "script-src 'self'",
            "style-src 'self'",
            "img-src 'self' data:",
            f"connect-src {' '.join(connect)}",
            "frame-src https://login.microsoftonline.com",
            "base-uri 'none'",
            "form-action 'none'",
            "frame-ancestors 'none'",
        ])

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        policy = self.policy(Headers(scope=scope).get("host", ""))
        cache = "no-store" if scope["path"].startswith("/api/") else "no-cache"

        async def send_secured(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Content-Security-Policy"] = policy
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Referrer-Policy"] = "no-referrer"
                headers["Cache-Control"] = cache
            await send(message)

        await self.app(scope, receive, send_secured)


async def _tell(ws: WebSocket, event: dict[str, Any]) -> None:
    try:
        await ws.send_json(event)
    except (RuntimeError, WebSocketDisconnect):
        pass  # the browser is already gone


async def _close(ws: WebSocket, code: int = 1000) -> None:
    try:
        await ws.close(code=code)
    except (RuntimeError, WebSocketDisconnect):
        pass  # already closed, or the browser is already gone


async def _call(session: ClientSession, tool: str) -> dict[str, Any]:
    result = await session.call_tool(tool, {})
    if result.isError:
        raise RuntimeError(f"{tool} failed")
    return json.loads("".join(getattr(part, "text", "") for part in result.content))


async def check_access(mcp_url: str, token: str) -> dict[str, Any]:
    """Asks the document server what this user may read: the same calls the agent makes, as the same user."""
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=60) as http:
        async with streamable_http_client(mcp_url, http_client=http) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                who = await _call(session, "whoami")
                listing = await _call(session, "list_documents")
    return {
        "user": {"name": who.get("name"), "username": who.get("username"), "objectId": who.get("object_id")},
        "sources": listing.get("sources", []),
        "restrictedSources": listing.get("restricted_sources", 0),
    }


async def pump(ws: WebSocket, foundry: Any, relay: VoiceRelay) -> None:
    """Runs both directions until either side ends; the first exception (or end) stops the other direction."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + STARTUP_TIMEOUT

    async def from_foundry() -> None:
        while True:
            if relay.ready:
                raw = await foundry.recv()
            else:
                if loop.time() >= deadline:
                    raise StartupTimeout
                try:
                    raw = await asyncio.wait_for(foundry.recv(), deadline - loop.time())
                except TimeoutError:
                    raise StartupTimeout from None
            await relay.from_foundry(json.loads(raw))

    async def from_browser() -> None:
        while True:
            try:
                message = await ws.receive_json()
            except ValueError:
                continue  # not JSON: ignore
            if isinstance(message, dict):
                await relay.from_browser(message)

    tasks = [asyncio.create_task(from_foundry()), asyncio.create_task(from_browser())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def serve_voice(ws: WebSocket, settings: Settings, foundry_token: str, mcp_token: str) -> None:
    headers = {"Authorization": f"Bearer {foundry_token}", "Foundry-Features": "VoiceAgents=V1Preview"}
    await _tell(ws, {"type": "status", "state": "connecting"})
    try:
        async with websockets.connect(
            settings.voice_url(str(uuid.uuid4())), additional_headers=headers, open_timeout=30, max_size=16 * 1024 * 1024
        ) as foundry:
            relay = VoiceRelay(
                to_foundry=lambda event: foundry.send(json.dumps(event)),
                to_browser=ws.send_json,
                mcp_url=settings.mcp_url,
                mcp_token=mcp_token,
            )
            await relay.start()
            await pump(ws, foundry, relay)
    except InvalidStatus as error:
        status = error.response.status_code
        message = FOUNDRY_FAILURES.get(status, f"Foundry refused the connection (HTTP {status}).")
        await _tell(ws, {"type": "error", "fatal": True, "message": message})
    except StartupTimeout:
        await _tell(ws, {"type": "error", "fatal": True, "message": "The voice agent did not finish loading the document tools in time."})
    except ConnectionClosed as closed:
        reason = getattr(closed.rcvd, "reason", "") or "The voice session ended."
        await _tell(ws, {"type": "status", "state": "closed", "detail": reason})
    except (OSError, TimeoutError, WebSocketException) as error:
        log.warning("Foundry connection failed: %s", type(error).__name__)
        await _tell(ws, {"type": "error", "fatal": True, "message": "Could not reach the Foundry voice endpoint."})
    except (WebSocketDisconnect, RuntimeError):
        pass  # the browser left


def create_app(settings: Settings) -> Starlette:
    async def index(_: Request) -> FileResponse:
        return FileResponse(STATIC / "index.html")

    async def redirect_page(_: Request) -> FileResponse:
        return FileResponse(STATIC / "redirect.html")

    async def healthz(_: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    async def config(_: Request) -> JSONResponse:
        return JSONResponse({
            "tenantId": settings.tenant_id,
            "clientId": settings.client_app_id,
            "mcpScope": settings.mcp_scope,
            "foundryScope": FOUNDRY_SCOPE,
            "agentName": settings.agent_name,
            "users": list(settings.test_users),
        })

    async def access(request: Request) -> JSONResponse:
        if not settings.origin_allowed(request.headers.get("origin")):
            return JSONResponse({"error": "Origin not allowed."}, status_code=403)
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not valid_token(token):
            return JSONResponse({"error": "Missing sign-in token."}, status_code=401)
        try:
            return JSONResponse(await check_access(settings.mcp_url, token))
        except Exception as error:  # any failure means the document server did not accept this sign-in
            log.warning("Access check failed: %s", type(error).__name__)
            message = "The document server did not accept this sign-in (expired token or wrong account?)."
            return JSONResponse({"error": message}, status_code=502)

    async def voice(ws: WebSocket) -> None:
        if not settings.origin_allowed(ws.headers.get("origin")):
            await ws.close(code=1008)  # refused before the handshake completes
            return
        await ws.accept()
        try:
            start = await asyncio.wait_for(ws.receive_json(), timeout=15)
            foundry_token, mcp_token = start["foundryToken"], start["mcpToken"]
            if start.get("type") != "start" or not (valid_token(foundry_token) and valid_token(mcp_token)):
                raise ValueError("bad start message")
        except (TimeoutError, WebSocketDisconnect, ValueError, KeyError, TypeError):
            await _tell(ws, {"type": "error", "fatal": True, "message": "The session start was rejected: sign in again."})
            await _close(ws, 1008)
            return
        try:
            await serve_voice(ws, settings, foundry_token, mcp_token)
        finally:
            await _close(ws)

    routes = [
        Route("/", index),
        Route("/redirect.html", redirect_page),
        Route("/healthz", healthz),
        Route("/api/config", config),
        Route("/api/access", access, methods=["POST"]),
        WebSocketRoute("/ws", voice),
        Mount("/static", app=StaticFiles(directory=STATIC), name="static"),
    ]
    return Starlette(routes=routes, middleware=[Middleware(SecurityHeaders, settings=settings)])


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
for noisy in ("websockets", "httpx", "mcp"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

app = create_app(Settings.load())


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the document voice agent web UI on this machine.")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="do not open the page in the default browser")
    args = parser.parse_args()
    url = f"http://localhost:{args.port}/"
    print(f"Document voice agent UI: {url}  (Ctrl+C to stop)")
    if not args.no_browser:
        threading.Timer(1.5, webbrowser.open, args=[url]).start()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
