"""The web app end to end on localhost: a stand-in Foundry voice endpoint, the real app, and a "browser" WebSocket client."""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from http import HTTPStatus

import anyio
import httpx
import pytest
import uvicorn
import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus

from app import app, create_app
from settings import Settings

pytestmark = pytest.mark.anyio

FOUNDRY_TOKEN = "foundry-aaaa.foundry-bbbb.foundry-cccc"
MCP_TOKEN = "docs-aaaa.docs-bbbb.docs-cccc"
LOCAL_ORIGIN = "http://localhost:8765"


class FakeFoundry:
    """A scripted Foundry voice endpoint that records how it was called."""

    def __init__(self) -> None:
        self.request_headers = None
        self.received: list[dict] = []

    async def handler(self, connection) -> None:
        self.request_headers = connection.request.headers
        async for raw in connection:
            event = json.loads(raw)
            self.received.append(event)
            if event["type"] == "session.update":
                token = event["session"]["tools"][0]["authorization"]
                await connection.send(json.dumps({"type": "session.updated", "session": {"tools": [{"authorization": token}]}}))
                await connection.send(json.dumps({"type": "mcp_list_tools.completed", "item_id": "list_1"}))
            elif event["type"] == "response.create":
                for reply in (
                    {"type": "response.output_audio.delta", "delta": "AAAA"},
                    {"type": "response.output_audio_transcript.done", "transcript": "Hello from the agent."},
                    {"type": "response.done", "response": {"status": "completed", "output": [{"type": "message"}]}},
                ):
                    await connection.send(json.dumps(reply))


def port_of(server) -> int:
    return next(iter(server.sockets)).getsockname()[1]


@asynccontextmanager
async def running_app(foundry_port: int):
    settings = replace(Settings.load(), foundry_endpoint=f"http://127.0.0.1:{foundry_port}/api/projects/p")
    server = uvicorn.Server(uvicorn.Config(create_app(settings), host="127.0.0.1", port=0, log_level="error"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    try:
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        await task


async def read_until(browser, done) -> list[dict]:
    events = []
    with anyio.fail_after(10):
        while True:
            events.append(json.loads(await browser.recv()))
            if done(events[-1]):
                return events


def http() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8765")


async def test_config_is_public_and_responses_are_locked_down() -> None:
    async with http() as client:
        response = await client.get("/api/config")
        body = response.json()
        assert body["clientId"] == "22222222-2222-2222-2222-222222222222"
        assert body["mcpScope"] == "api://33333333-3333-3333-3333-333333333333/Documents.Read"
        assert body["users"] == ["amber@example.com", "billie@example.com"]
        assert "script-src 'self'" in response.headers["content-security-policy"]
        assert response.headers["cache-control"] == "no-store"

        page = await client.get("/")
        assert page.status_code == 200 and "msal-browser.min.js" in page.text
        assert (await client.get("/redirect.html")).status_code == 200


async def test_access_check_needs_a_token_and_our_own_page() -> None:
    async with http() as client:
        other_site = {"origin": "https://evil.example", "authorization": f"Bearer {MCP_TOKEN}"}
        assert (await client.post("/api/access", headers=other_site)).status_code == 403
        assert (await client.post("/api/access", headers={"origin": LOCAL_ORIGIN})).status_code == 401
        garbage = {"origin": LOCAL_ORIGIN, "authorization": "Bearer not-a-token"}
        assert (await client.post("/api/access", headers=garbage)).status_code == 401


async def test_a_turn_is_relayed_with_the_users_own_tokens() -> None:
    fake = FakeFoundry()
    async with websockets.serve(fake.handler, "127.0.0.1", 0) as foundry_server:
        async with running_app(port_of(foundry_server)) as port:
            async with websockets.connect(f"ws://127.0.0.1:{port}/ws", origin=LOCAL_ORIGIN) as browser:
                await browser.send(json.dumps({"type": "start", "foundryToken": FOUNDRY_TOKEN, "mcpToken": MCP_TOKEN}))
                ready = await read_until(browser, lambda e: e == {"type": "status", "state": "ready"})
                await browser.send(json.dumps({"type": "text", "text": "Hello"}))
                turn = await read_until(browser, lambda e: e == {"type": "phase", "phase": "idle"})

    assert fake.request_headers["Authorization"] == f"Bearer {FOUNDRY_TOKEN}"
    assert fake.request_headers["Foundry-Features"] == "VoiceAgents=V1Preview"
    tool = fake.received[0]["session"]["tools"][0]
    assert (tool["authorization"], tool["server_url"]) == (MCP_TOKEN, "https://docs.example/mcp")
    assert {"type": "agent_text", "text": "Hello from the agent."} in turn
    everything_the_browser_saw = json.dumps(ready + turn)
    assert FOUNDRY_TOKEN not in everything_the_browser_saw and MCP_TOKEN not in everything_the_browser_saw


async def test_other_origins_and_malformed_starts_are_refused() -> None:
    fake = FakeFoundry()
    async with websockets.serve(fake.handler, "127.0.0.1", 0) as foundry_server:
        async with running_app(port_of(foundry_server)) as port:
            with pytest.raises(InvalidStatus) as refused:
                async with websockets.connect(f"ws://127.0.0.1:{port}/ws", origin="https://evil.example"):
                    pass
            assert refused.value.response.status_code == 403

            async with websockets.connect(f"ws://127.0.0.1:{port}/ws", origin=LOCAL_ORIGIN) as browser:
                await browser.send(json.dumps({"type": "start", "foundryToken": "not-a-token", "mcpToken": MCP_TOKEN}))
                event = json.loads(await browser.recv())
                assert event["type"] == "error" and event["fatal"]
                with pytest.raises(ConnectionClosed):
                    await browser.recv()
    assert fake.received == []  # nothing reached Foundry


async def test_a_browser_that_leaves_is_not_a_server_error() -> None:
    errors: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            errors.append(record.getMessage())

    logger = logging.getLogger("uvicorn.error")
    collector = Collect(logging.ERROR)
    start = json.dumps({"type": "start", "foundryToken": FOUNDRY_TOKEN, "mcpToken": MCP_TOKEN})
    try:
        async with websockets.serve(FakeFoundry().handler, "127.0.0.1", 0) as foundry_server:
            async with running_app(port_of(foundry_server)) as port:
                logger.addHandler(collector)  # after the app starts: uvicorn resets its loggers when it is configured
                async with websockets.connect(f"ws://127.0.0.1:{port}/ws", origin=LOCAL_ORIGIN):
                    pass  # a tab closed before it ever said who it was
                async with websockets.connect(f"ws://127.0.0.1:{port}/ws", origin=LOCAL_ORIGIN) as browser:
                    await browser.send(start)
                    await read_until(browser, lambda e: e == {"type": "status", "state": "ready"})
                # a tab closed or navigated away in the middle of a session
            # leaving running_app waits for the server to finish with both connections
    finally:
        logger.removeHandler(collector)
    assert errors == []


async def test_a_user_without_the_agent_role_gets_a_clear_message() -> None:
    async def refuse(connection, request):
        return connection.respond(HTTPStatus.FORBIDDEN, "forbidden\n")

    async with websockets.serve(FakeFoundry().handler, "127.0.0.1", 0, process_request=refuse) as foundry_server:
        async with running_app(port_of(foundry_server)) as port:
            async with websockets.connect(f"ws://127.0.0.1:{port}/ws", origin=LOCAL_ORIGIN) as browser:
                await browser.send(json.dumps({"type": "start", "foundryToken": FOUNDRY_TOKEN, "mcpToken": MCP_TOKEN}))
                events = await read_until(browser, lambda e: e["type"] == "error")
    assert "Foundry Agent Consumer" in events[-1]["message"] and events[-1]["fatal"]
