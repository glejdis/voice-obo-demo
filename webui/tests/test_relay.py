"""The relay's behaviour: tool results get a follow-up answer, stop really stops, and no token ever reaches the browser."""
from __future__ import annotations

import json

import pytest

from voice_relay import MAX_TEXT, VoiceRelay, summarize

pytestmark = pytest.mark.anyio

MCP_TOKEN = "secret-aaaa.secret-bbbb.secret-cccc"


class Harness:
    def __init__(self) -> None:
        self.foundry: list[dict] = []
        self.browser: list[dict] = []

        async def to_foundry(event: dict) -> None:
            self.foundry.append(event)

        async def to_browser(event: dict) -> None:
            self.browser.append(event)

        self.relay = VoiceRelay(to_foundry, to_browser, "https://docs.example/mcp", MCP_TOKEN)

    def sent(self, kind: str) -> list[dict]:
        return [e for e in self.foundry if e["type"] == kind]

    def shown(self, kind: str) -> list[dict]:
        return [e for e in self.browser if e["type"] == kind]

    async def feed(self, *events: dict) -> None:
        for event in events:
            await self.relay.from_foundry(event)


def call_added(call_id: str = "mcp_1") -> dict:
    return {"type": "response.output_item.added", "item": {"id": call_id, "type": "mcp_call"}}


def call_only_response(call_id: str = "mcp_1") -> dict:
    return {"type": "response.done", "response": {"status": "completed", "output": [{"id": call_id, "type": "mcp_call"}]}}


def call_completed(call_id: str = "mcp_1") -> dict:
    return {"type": "response.mcp_call.completed", "item_id": call_id}


def call_item(call_id: str = "mcp_1") -> dict:
    output = {"results": [{"source": "hr-docs", "document": "salary.txt"}], "restricted_sources": 1}
    return {"type": "conversation.item.done", "item": {
        "id": call_id, "type": "mcp_call", "name": "search_documents",
        "arguments": '{"query": "pay band"}', "output": json.dumps(output), "error": None,
    }}


def answer_response(call_id: str = "mcp_1") -> dict:
    output = [{"id": call_id, "type": "mcp_call"}, {"id": "item_2", "type": "message"}]
    return {"type": "response.done", "response": {"status": "completed", "output": output}}


async def test_tool_results_get_exactly_one_follow_up_response() -> None:
    h = Harness()
    await h.relay.from_browser({"type": "text", "text": "What is the pay band?"})
    assert [e["type"] for e in h.foundry] == ["conversation.item.create", "response.create"]

    await h.feed(call_added(), call_only_response())  # the model only called a tool so far
    assert len(h.sent("response.create")) == 1
    assert h.browser[-1] != {"type": "phase", "phase": "idle"}

    await h.feed(call_completed())  # tool finished: now ask the model to use the result
    assert len(h.sent("response.create")) == 2

    await h.feed(call_item(), answer_response())  # it answered: nothing more to ask, panel is idle again
    assert len(h.sent("response.create")) == 2
    assert h.shown("tool")[0]["summary"] == "“pay band” → 1 hit · 1 restricted"
    assert h.browser[-1] == {"type": "phase", "phase": "idle"}


async def test_no_token_ever_reaches_the_browser() -> None:
    h = Harness()
    await h.relay.start()
    session = h.foundry[0]["session"]
    assert session["tools"][0]["authorization"] == MCP_TOKEN  # it does reach the voice session
    assert session["tools"][0]["server_url"] == "https://docs.example/mcp"

    echo = {"type": "session.updated", "session": {"tools": [{"authorization": MCP_TOKEN, "headers": {"x": MCP_TOKEN}}]}}
    await h.feed(echo, {"type": "mcp_list_tools.completed"}, call_item(), answer_response())
    assert "secret-" not in json.dumps(h.browser)


async def test_stop_prevents_late_tool_results_from_restarting_the_agent() -> None:
    h = Harness()
    await h.relay.from_browser({"type": "text", "text": "question"})
    await h.feed(call_added(), call_only_response())
    await h.relay.from_browser({"type": "cancel"})
    await h.feed(call_completed())
    assert len(h.sent("response.create")) == 1  # only the original question

    await h.relay.from_browser({"type": "text", "text": "next question"})  # a new question works again
    assert len(h.sent("response.create")) == 2


async def test_stop_cancels_a_response_that_is_still_running() -> None:
    h = Harness()
    await h.relay.from_browser({"type": "text", "text": "question"})
    await h.relay.from_browser({"type": "cancel"})
    assert len(h.sent("response.cancel")) == 1


async def test_cancelled_response_does_not_leave_the_panel_stuck() -> None:
    h = Harness()
    await h.relay.from_browser({"type": "text", "text": "question"})
    await h.feed(call_added(), {"type": "response.done", "response": {"status": "cancelled", "output": []}})
    assert h.browser[-1] == {"type": "phase", "phase": "idle"}


async def test_only_real_errors_are_shown() -> None:
    h = Harness()
    await h.feed({"type": "error", "error": {"message": "Conversation already has an active response in progress."}})
    assert h.shown("error") == []
    await h.feed({"type": "error", "error": {"message": "Missing required parameter: 'type'."}})
    assert [e["message"] for e in h.shown("error")] == ["Missing required parameter: 'type'."]


async def test_speech_events_become_ui_events() -> None:
    h = Harness()
    await h.feed(
        {"type": "input_audio_buffer.speech_started"},
        {"type": "conversation.item.input_audio_transcription.completed", "transcript": " What is the Q3 revenue? "},
        {"type": "response.output_audio.delta", "delta": "AAAA"},
        {"type": "response.output_audio.delta", "delta": "BBBB"},
        {"type": "response.output_audio_transcript.done", "transcript": "About 48 million."},
    )
    kinds = [e["type"] for e in h.browser]
    assert kinds[:2] == ["flush", "phase"]  # speaking over the agent cuts its audio off
    assert {"type": "user_text", "text": "What is the Q3 revenue?"} in h.browser
    assert [e["data"] for e in h.shown("audio")] == ["AAAA", "BBBB"]
    assert [e["phase"] for e in h.shown("phase")].count("speaking") == 1
    assert {"type": "agent_text", "text": "About 48 million."} in h.browser


async def test_browser_input_is_limited() -> None:
    h = Harness()
    await h.relay.from_browser({"type": "audio", "data": "A" * (64 * 1024 + 1)})
    await h.relay.from_browser({"type": "audio", "data": 42})
    await h.relay.from_browser({"type": "text", "text": "   "})
    assert h.foundry == []
    await h.relay.from_browser({"type": "text", "text": "x" * (MAX_TEXT + 500)})
    created = h.sent("conversation.item.create")[0]
    assert len(created["item"]["content"][0]["text"]) == MAX_TEXT


@pytest.mark.parametrize(
    ("name", "arguments", "output", "ok", "expected"),
    [
        ("whoami", {}, {"name": "Amber Rodriguez"}, True, "signed in as Amber Rodriguez"),
        ("list_documents", {}, {"sources": [{"source": "public-docs", "documents": ["a", "b"]}], "restricted_sources": 2}, True,
         "readable: public-docs (2) · 2 restricted"),
        ("search_documents", {"query": "bonus"}, {"results": [], "restricted_sources": 3}, True, "“bonus” → 0 hits · 3 restricted"),
        ("read_document", {"source": "hr-docs", "document": "salary.txt"}, None, False, "not available to this user"),
    ],
)
def test_tool_summaries(name, arguments, output, ok, expected) -> None:
    assert summarize(name, arguments, output, ok) == expected
