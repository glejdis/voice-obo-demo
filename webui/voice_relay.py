"""Relays one browser panel to one Foundry voice session; the document tools run as the signed-in user.

The browser sends the user's own access tokens once. The Foundry token opens the voice connection (done by the caller),
the document-server token is handed to the voice session as the MCP tool's authorization. Events are translated into
small UI events, so tokens and raw session data never travel back to the browser.
"""
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

Send = Callable[[dict[str, Any]], Awaitable[None]]

MAX_TEXT = 2000
MAX_AUDIO_BASE64 = 64 * 1024
RESULT_CLIP = 6000
# Races between our own response.create and the service's: harmless, so not shown to the user.
BENIGN_ERRORS = ("active response",)


def _parse_json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _clip(value: Any) -> Any:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return value if len(text) <= RESULT_CLIP else text[:RESULT_CLIP] + "…"


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def summarize(name: str, arguments: Any, output: Any, ok: bool) -> str:
    args = arguments if isinstance(arguments, dict) else {}
    out = output if isinstance(output, dict) else {}
    if not ok:
        return "not available to this user" if name == "read_document" else "the tool call failed"
    if name == "whoami":
        return f"signed in as {out.get('name') or out.get('username') or 'unknown'}"
    if name == "list_documents":
        readable = ", ".join(f"{s.get('source')} ({len(s.get('documents') or [])})" for s in out.get("sources") or [])
        return f"readable: {readable or 'nothing'} · {out.get('restricted_sources', 0)} restricted"
    if name == "search_documents":
        hits = len(out.get("results") or [])
        return f"“{args.get('query', '')}” → {_plural(hits, 'hit')} · {out.get('restricted_sources', 0)} restricted"
    if name == "read_document":
        return f"{args.get('source')}/{args.get('document')} → read"
    return "ok"


class VoiceRelay:
    def __init__(self, to_foundry: Send, to_browser: Send, mcp_url: str, mcp_token: str) -> None:
        self._to_foundry = to_foundry
        self._to_browser = to_browser
        self._mcp_url = mcp_url
        self._mcp_token = mcp_token
        self._active_response = False
        self._pending_results = False
        self._suppress_results = False
        self._speaking = False
        self._open_calls: set[str] = set()
        self._shown_calls: set[str] = set()
        self.ready = False

    async def start(self) -> None:
        await self._to_foundry({
            "type": "session.update",
            "session": {
                "type": "realtime",
                "tools": [{
                    "type": "mcp",
                    "server_label": "documents",
                    "server_url": self._mcp_url,
                    "authorization": self._mcp_token,
                    "require_approval": "never",
                }],
                "tool_choice": "auto",
            },
        })

    # ---- browser -> Foundry -------------------------------------------------------------------
    async def from_browser(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind == "audio":
            data = message.get("data")
            if isinstance(data, str) and 0 < len(data) <= MAX_AUDIO_BASE64:
                await self._to_foundry({"type": "input_audio_buffer.append", "audio": data})
        elif kind == "text":
            text = message.get("text")
            if isinstance(text, str) and text.strip():
                await self._ask(text.strip()[:MAX_TEXT])
        elif kind == "cancel":
            await self._cancel()

    async def _ask(self, text: str) -> None:
        self._suppress_results = False
        await self._to_foundry({
            "type": "conversation.item.create",
            "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
        })
        self._active_response = True
        await self._to_foundry({"type": "response.create"})
        await self._to_browser({"type": "phase", "phase": "thinking"})

    async def _cancel(self) -> None:
        # Tool calls still running must not make the agent answer after the user pressed stop.
        self._suppress_results = True
        self._pending_results = False
        if self._active_response:
            await self._to_foundry({"type": "response.cancel"})
        await self._to_browser({"type": "phase", "phase": "idle"})

    # ---- Foundry -> browser -------------------------------------------------------------------
    async def from_foundry(self, event: dict[str, Any]) -> None:
        kind = event.get("type", "")
        item = event.get("item") or {}

        if kind == "mcp_list_tools.completed":
            self.ready = True
            await self._to_browser({"type": "status", "state": "ready"})
        elif kind == "mcp_list_tools.failed":
            await self._to_browser({
                "type": "error", "fatal": True,
                "message": "The voice agent could not load the document tools (sign-in token rejected or document server unreachable).",
            })
        elif kind == "input_audio_buffer.speech_started":
            self._suppress_results = False
            await self._to_browser({"type": "flush"})
            await self._to_browser({"type": "phase", "phase": "listening"})
        elif kind == "input_audio_buffer.speech_stopped":
            await self._to_browser({"type": "phase", "phase": "thinking"})
        elif kind == "conversation.item.input_audio_transcription.completed":
            text = (event.get("transcript") or "").strip()
            if text:
                await self._to_browser({"type": "user_text", "text": text})
        elif kind == "response.created":
            self._active_response = True
        elif kind == "response.output_audio.delta":
            if event.get("delta"):
                if not self._speaking:
                    self._speaking = True
                    await self._to_browser({"type": "phase", "phase": "speaking"})
                await self._to_browser({"type": "audio", "data": event["delta"]})
        elif kind == "response.output_audio_transcript.done":
            text = (event.get("transcript") or "").strip()
            if text:
                await self._to_browser({"type": "agent_text", "text": text})
        elif kind == "response.output_item.added" and item.get("type") == "mcp_call":
            self._open_calls.add(item.get("id", ""))
        elif kind in ("response.mcp_call.completed", "response.mcp_call.failed"):
            self._open_calls.discard(event.get("item_id", ""))
            if not self._suppress_results:
                self._pending_results = True
            await self._continue()
        elif kind == "conversation.item.done" and item.get("type") == "mcp_call":
            await self._show_tool_call(item)
        elif kind == "response.done":
            await self._on_response_done(event.get("response") or {})
        elif kind == "error":
            await self._on_error(event.get("error") or {})

    async def _continue(self) -> None:
        """Tool results only reach the model once we ask for another response."""
        if self._pending_results and not self._active_response and not self._open_calls:
            self._pending_results = False
            self._active_response = True
            await self._to_foundry({"type": "response.create"})

    async def _on_response_done(self, response: dict[str, Any]) -> None:
        self._active_response = False
        self._speaking = False
        if response.get("status") in ("cancelled", "failed", "incomplete"):
            self._open_calls.clear()
            self._pending_results = False
            if response.get("status") == "failed":
                await self._to_browser({"type": "error", "message": "The voice agent could not complete that answer."})
        else:
            output = response.get("output") or []
            last_call = max((i for i, o in enumerate(output) if o.get("type") == "mcp_call"), default=-1)
            if last_call >= 0 and any(o.get("type") == "message" for o in output[last_call + 1:]):
                self._pending_results = False  # the model already answered after its last tool call
            await self._continue()
        if not (self._pending_results or self._open_calls or self._active_response):
            await self._to_browser({"type": "phase", "phase": "idle"})

    async def _show_tool_call(self, item: dict[str, Any]) -> None:
        call_id = item.get("id", "")
        if call_id in self._shown_calls:
            return
        self._shown_calls.add(call_id)
        name = item.get("name") or "tool"
        arguments = _parse_json(item.get("arguments"))
        output = _parse_json(item.get("output"))
        ok = not item.get("error") and (output is None or isinstance(output, dict))
        await self._to_browser({
            "type": "tool",
            "name": name,
            "ok": ok,
            "summary": summarize(name, arguments, output, ok),
            "arguments": arguments,
            "result": _clip(output if output is not None else item.get("error")),
        })

    async def _on_error(self, error: dict[str, Any]) -> None:
        message = str(error.get("message") or error)
        if any(hint in message.lower() for hint in BENIGN_ERRORS):
            return
        self._active_response = False
        await self._to_browser({"type": "error", "message": message})
