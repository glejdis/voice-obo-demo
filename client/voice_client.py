"""Talk to the document voice agent as a signed-in user.

The user's own access token for the document MCP server is handed to the voice session, so every tool call runs as
that user (OAuth on-behalf-of inside the MCP server) and only the documents that user may read come back.

  python client/voice_client.py --login-hint AmberR@<tenant>                      live voice (microphone + speakers)
  python client/voice_client.py --login-hint AmberR@<tenant> --text "What is in the Q3 budget?"   typed turn
  python client/voice_client.py --login-hint AmberR@<tenant> --wav question.wav   speech-in / speech-out, no microphone

--login-hint opens a browser sign-in for that user. Without it your `az login` account is used, which first needs
`python scripts/setup_entra.py --cli-preauth`.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid
import wave
from pathlib import Path

import jwt
import msal
import websockets

ROOT = Path(__file__).resolve().parent.parent
STATE = json.loads((ROOT / ".state.json").read_text(encoding="utf-8-sig"))
SAMPLE_RATE = 24000
CHUNK_BYTES = SAMPLE_RATE // 10 * 2  # 100 ms of 16-bit mono
FOUNDRY_SCOPE = "https://ai.azure.com/.default"
MCP_SCOPE = f"api://{STATE['serverAppId']}/Documents.Read"
QUIET_EVENTS = ("audio.delta", "audio_transcript.delta", "arguments.delta", "input_audio_buffer.append")


class Tokens:
    """Access tokens for the two resources involved: the Foundry voice endpoint and the document MCP server."""

    def __init__(self, login_hint: str | None) -> None:
        self.login_hint = login_hint
        self.account = None
        self.app = None
        if login_hint:
            self.app = msal.PublicClientApplication(
                STATE["clientAppId"], authority=f"https://login.microsoftonline.com/{STATE['tenantId']}"
            )

    def get(self, scope: str) -> str:
        if self.app is None:
            return self._from_cli(scope)
        if self.account:
            result = self.app.acquire_token_silent([scope], account=self.account)
            if result and "access_token" in result:
                return result["access_token"]
        result = self.app.acquire_token_interactive([scope], login_hint=self.login_hint, timeout=300)
        if "access_token" not in result:
            sys.exit(f"Sign-in failed: {result.get('error_description') or result}")
        self.account = self.app.get_accounts(username=result["id_token_claims"]["preferred_username"])[0]
        return result["access_token"]

    @staticmethod
    def _from_cli(scope: str) -> str:
        az = shutil.which("az") or "az"
        out = subprocess.run(
            [az, "account", "get-access-token", "--scope", scope, "--query", "accessToken", "-o", "tsv"],
            capture_output=True, text=True, check=False,
        )
        if out.returncode != 0 or not out.stdout.strip():
            sys.exit(f"Azure CLI could not get a token for {scope}:\n{out.stderr[-500:]}")
        return out.stdout.strip()


class Speaker:
    """Plays the agent's PCM audio on a background thread so the event loop never blocks."""

    def __init__(self) -> None:
        import sounddevice

        self.stream = sounddevice.RawOutputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16")
        self.stream.start()
        self.pending: queue.Queue[bytes] = queue.Queue()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while True:
            self.stream.write(self.pending.get())

    def play(self, pcm: bytes) -> None:
        self.pending.put(pcm)

    def flush(self) -> None:
        with self.pending.mutex:
            self.pending.queue.clear()


class VoiceSession:
    def __init__(self, ws, args: argparse.Namespace, speaker: Speaker | None) -> None:
        self.ws = ws
        self.args = args
        self.speaker = speaker
        self.tools_ready = asyncio.Event()
        self.tools_failed: str | None = None
        self.turn_done = asyncio.Event()
        self.failure: str | None = None
        self.active_response = False
        self.pending_results = False
        self.open_calls: set[str] = set()
        self.shown_calls: set[str] = set()
        self.mute_until = 0.0
        self.saved_audio = bytearray()
        self.agent_audio_bytes = 0
        self.tool_calls: list[str] = []

    async def send(self, event: dict) -> None:
        if self.args.verbose and event["type"] != "input_audio_buffer.append":
            print("  ->", event["type"], json.dumps(event)[:300])
        await self.ws.send(json.dumps(event))

    async def configure(self, mcp_token: str) -> None:
        await self.send({
            "type": "session.update",
            "session": {
                "type": "realtime",
                "tools": [{
                    "type": "mcp",
                    "server_label": "documents",
                    "server_url": STATE["mcpUrl"],
                    "authorization": mcp_token,
                    "require_approval": "never",
                }],
                "tool_choice": "auto",
            },
        })
        try:
            await asyncio.wait_for(self.tools_ready.wait(), timeout=45)
        except asyncio.TimeoutError:
            sys.exit("The voice agent never reported the document tools (no mcp_list_tools event).")
        if self.tools_failed:
            sys.exit(f"The voice agent could not load the document tools: {self.tools_failed}")

    async def receive(self) -> None:
        try:
            async for raw in self.ws:
                await self.handle(json.loads(raw))
        except websockets.ConnectionClosed as closed:
            self.failure = self.failure or f"connection closed ({closed.code} {closed.reason})"
        finally:
            self.turn_done.set()
            self.tools_ready.set()

    async def handle(self, event: dict) -> None:
        kind = event.get("type", "")
        if self.args.verbose and not kind.endswith(QUIET_EVENTS):
            print("  <-", kind, json.dumps(event)[:400])

        if kind == "error":
            self.failure = json.dumps(event.get("error", event))
            print(f"[error] {self.failure}")
            self.active_response = False
            self.turn_done.set()
        elif kind == "mcp_list_tools.completed":
            self.tools_ready.set()
        elif kind == "mcp_list_tools.failed":
            self.tools_failed = json.dumps(event)
            self.tools_ready.set()
        elif kind == "conversation.item.input_audio_transcription.completed":
            print(f"You: {event.get('transcript', '').strip()}")
        elif kind == "input_audio_buffer.speech_started" and self.speaker and self.args.barge_in:
            self.speaker.flush()
        elif kind == "response.created":
            self.active_response = True
        elif kind == "response.output_audio.delta":
            self.on_audio(base64.b64decode(event.get("delta", "")))
        elif kind == "response.output_audio_transcript.done":
            print(f"Agent: {event.get('transcript', '').strip()}")
        elif kind == "response.output_item.added" and event.get("item", {}).get("type") == "mcp_call":
            self.open_calls.add(event["item"]["id"])
        elif kind in ("response.mcp_call.completed", "response.mcp_call.failed"):
            self.open_calls.discard(event.get("item_id"))
            self.pending_results = True
            await self.continue_after_tools()
        elif kind == "conversation.item.done" and event.get("item", {}).get("type") == "mcp_call":
            self.show_tool_call(event["item"])
        elif kind == "response.done":
            self.active_response = False
            self.note_spoken_answer(event.get("response", {}).get("output", []))
            await self.continue_after_tools()
            if not self.pending_results and not self.open_calls:
                self.turn_done.set()

    def show_tool_call(self, item: dict) -> None:
        if item["id"] in self.shown_calls:
            return
        self.shown_calls.add(item["id"])
        try:
            arguments = json.dumps(json.loads(item.get("arguments") or "{}"))
        except ValueError:
            arguments = str(item.get("arguments"))
        try:
            result = json.loads(item.get("output") or "{}")
        except ValueError:
            result = {}
        facts = [f"{key}={len(result[key]) if isinstance(result[key], list) else result[key]}"
                 for key in ("results", "restricted_sources") if key in result]
        outcome = f"failed: {item['error']}" if item.get("error") else "ok " + " ".join(facts)
        self.tool_calls.append(f"{item.get('name')} {arguments} -> {outcome}")
        print(f"[tool] {item.get('name')} {arguments} -> {outcome}".rstrip())

    def note_spoken_answer(self, output: list[dict]) -> None:
        """Tool results need a follow-up response unless the model already spoke after its last tool call."""
        last_call = max((i for i, item in enumerate(output) if item.get("type") == "mcp_call"), default=-1)
        if last_call >= 0 and any(item.get("type") == "message" for item in output[last_call + 1:]):
            self.pending_results = False

    async def continue_after_tools(self) -> None:
        if self.pending_results and not self.active_response and not self.open_calls:
            self.pending_results = False
            self.active_response = True
            await self.send({"type": "response.create"})

    def on_audio(self, pcm: bytes) -> None:
        self.agent_audio_bytes += len(pcm)
        if self.args.save_audio:
            self.saved_audio.extend(pcm)
        if self.speaker:
            self.speaker.play(pcm)
            self.mute_until = max(time.monotonic(), self.mute_until) + len(pcm) / 2 / SAMPLE_RATE

    async def ask_text(self, text: str) -> None:
        print(f"You: {text}")
        self.turn_done.clear()
        await self.send({
            "type": "conversation.item.create",
            "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
        })
        self.active_response = True
        await self.send({"type": "response.create"})
        await self.wait_for_turn()

    async def ask_wav(self, path: str) -> None:
        with wave.open(path, "rb") as wav:
            if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (SAMPLE_RATE, 1, 2):
                sys.exit(f"{path} must be a 24 kHz, 16-bit, mono WAV (see client/make_question_wav.ps1).")
            pcm = wav.readframes(wav.getnframes())
        pcm += bytes(CHUNK_BYTES * 20)  # two seconds of silence so the server VAD detects the end of speech
        self.turn_done.clear()
        for start in range(0, len(pcm), CHUNK_BYTES):
            await self.append_audio(pcm[start:start + CHUNK_BYTES])
            await asyncio.sleep(0.1)
        await self.wait_for_turn()

    async def append_audio(self, chunk: bytes) -> None:
        await self.send({"type": "input_audio_buffer.append", "audio": base64.b64encode(chunk).decode()})

    async def wait_for_turn(self) -> None:
        try:
            await asyncio.wait_for(self.turn_done.wait(), timeout=self.args.timeout)
        except asyncio.TimeoutError:
            sys.exit(f"No complete answer from the voice agent within {self.args.timeout}s.")

    async def live(self) -> None:
        """Stream the microphone to the agent until Ctrl+C. The mic is muted while the agent is talking unless --barge-in."""
        import sounddevice

        loop = asyncio.get_running_loop()
        chunks: asyncio.Queue[bytes] = asyncio.Queue()
        microphone = sounddevice.RawInputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="int16", blocksize=CHUNK_BYTES // 2,
            callback=lambda data, *_: loop.call_soon_threadsafe(chunks.put_nowait, bytes(data)),
        )
        print("Listening - speak to the agent. Press Ctrl+C to stop.")
        with microphone:
            while not self.failure:
                chunk = await chunks.get()
                if self.args.barge_in or time.monotonic() > self.mute_until + 0.4:
                    await self.append_audio(chunk)


def describe(token: str) -> str:
    claims = jwt.decode(token, options={"verify_signature": False})
    return f"{claims.get('name')} <{claims.get('preferred_username')}>  (oid {claims.get('oid')})"


async def run(args: argparse.Namespace) -> int:
    tokens = Tokens(args.login_hint)
    foundry_token = tokens.get(FOUNDRY_SCOPE)
    mcp_token = tokens.get(MCP_SCOPE)
    print(f"Signed in as {describe(mcp_token)}")

    live = not (args.text or args.wav)
    speaker = Speaker() if live else None
    base = STATE["foundryProjectEndpoint"].replace("https://", "wss://")
    url = f"{base}/agents/{STATE['voiceAgentName']}/endpoint/protocols/voice?api-version=v1&agent_session_id={uuid.uuid4()}"
    headers = {"Authorization": f"Bearer {foundry_token}", "Foundry-Features": "VoiceAgents=V1Preview"}

    async with websockets.connect(url, additional_headers=headers, open_timeout=60, max_size=16 * 1024 * 1024) as ws:
        session = VoiceSession(ws, args, speaker)
        receiver = asyncio.create_task(session.receive())
        await session.configure(mcp_token)
        print("Document tools connected - they run with this user's own permissions.")

        try:
            if live:
                await session.live()
            else:
                for text in args.text:
                    await session.ask_text(text)
                for path in args.wav:
                    await session.ask_wav(path)
        except KeyboardInterrupt:
            pass
        finally:
            receiver.cancel()

    if args.save_audio and session.saved_audio:
        with wave.open(args.save_audio, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(SAMPLE_RATE)
            out.writeframes(bytes(session.saved_audio))
        print(f"Agent audio saved to {args.save_audio}")
    if not live:
        print(f"[summary] tool calls: {len(session.tool_calls)}, agent audio: {session.agent_audio_bytes} bytes")
    return 1 if session.failure else 0


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--login-hint", help="Sign in interactively (browser) as this user. Without it the Azure CLI account is used.")
    parser.add_argument("--text", action="append", default=[], help="Ask this typed question (repeatable) instead of live voice.")
    parser.add_argument("--wav", action="append", default=[], help="Send this 24 kHz mono 16-bit WAV as the spoken question (repeatable).")
    parser.add_argument("--save-audio", help="Write the agent's spoken answers to this WAV file (typed / WAV modes).")
    parser.add_argument("--barge-in", action="store_true", help="Live mode: keep the microphone open while the agent speaks (use headphones).")
    parser.add_argument("--timeout", type=int, default=90, help="Seconds to wait for each answer (default 90).")
    parser.add_argument("--verbose", action="store_true", help="Print every protocol event.")
    try:
        sys.exit(asyncio.run(run(parser.parse_args())))
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
