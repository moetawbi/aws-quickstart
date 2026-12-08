"""Offline checks for streamed chat replies - no network, no model.

    .venv/bin/python chat_stream_checks.py

The agent and the model are fakes, the chat API runs on a local port. It
covers what decides what a person sees while a reply is written: progress
lines with the text so far and the tool in use, throttled; one turn for a
new session's metadata and first message; a streamed POST /chat ending with
the usual reply (or an error line); and a plain JSON reply when the caller
does not ask for a stream. PASS/FAIL per check; exit code 0 = all passed.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.request
from types import SimpleNamespace

os.environ.setdefault("ANTHROPIC_API_KEY", "test-not-used")
os.environ.pop("CRM_API_BASE_URL", None)

import agent  # noqa: E402
import chat_api  # noqa: E402

failures: list[str] = []


def check(label: str, ok) -> None:
    print(("PASS " if ok else "FAIL ") + label)
    if not ok:
        failures.append(label)


# -- turning stream events into progress ------------------------------------------------
def event(kind, **fields):
    return SimpleNamespace(type=kind, **fields)


class FakeStream:
    def __init__(self, events, final):
        self.events, self.final = events, final

    def __iter__(self):
        return iter(self.events)

    def get_final_message(self):
        return self.final


seen: list[tuple[str, str | None]] = []
agent.PROGRESS_INTERVAL = 0  # every delta, for the check
progress = agent._Progress(lambda text, tool: seen.append((text, tool)))
final = SimpleNamespace(content=[])
returned = progress.consume(FakeStream([
    event("content_block_start", content_block=SimpleNamespace(type="thinking")),
    event("content_block_start", content_block=SimpleNamespace(type="tool_use", name="search_catalogue")),
    event("content_block_start", content_block=SimpleNamespace(type="text")),
    event("content_block_delta", delta=SimpleNamespace(type="text_delta", text="The 450 SX-F ")),
    event("content_block_delta", delta=SimpleNamespace(type="input_json_delta", partial_json="{")),
    event("content_block_delta", delta=SimpleNamespace(type="text_delta", text="is in stock.")),
], final))
check("a tool start is reported with no text yet", seen[0] == ("", "search_catalogue"))
check("the text grows delta by delta, the tool cleared once it writes",
      ("The 450 SX-F", None) in seen and seen[-1] == ("The 450 SX-F is in stock.", None))
check("the stream's final message is what the turn records", returned is final)

agent.PROGRESS_INTERVAL = 60  # throttled: only forced updates go out
seen.clear()
throttled = agent._Progress(lambda text, tool: seen.append((text, tool)))
throttled.consume(FakeStream([event("content_block_start", content_block=SimpleNamespace(type="text"))]
                             + [event("content_block_delta", delta=SimpleNamespace(type="text_delta", text="w "))] * 50, final))
check("updates are throttled, and the last state always goes out",
      len(seen) <= 2 and seen[-1][0] == ("w " * 50).strip())
agent.PROGRESS_INTERVAL = 0
check("a failing reader never breaks the turn",
      agent._Progress(lambda t, tool: 1 / 0).consume(FakeStream([event("content_block_start", content_block=SimpleNamespace(type="text"))], final)) is final)

# -- the first turn carries the session's metadata ----------------------------------
turn = chat_api.first_turn("[Chat metadata] Now (UAE time): Monday.", chat_api.PERSONA_CUSTOMER, "Do you have boots?")
check("a new session's metadata and first message are one turn",
      turn.startswith("[Chat metadata]") and turn.endswith("The customer's first message:\nDo you have boots?"))

# -- POST /chat, streamed and not -----------------------------------------------------
class FakeAgent:
    def __init__(self, persona=None, read_only=True, config=None, **kwargs):
        self.config, self.messages, self.turns = config, [], []

    def send(self, text, on_progress=None):
        self.turns.append(text)
        self.messages.append({"role": "assistant", "content": []})
        if "fail" in text:
            raise RuntimeError("boom")
        if on_progress:
            on_progress("", "search_catalogue")
            on_progress("We have", None)
            on_progress("We have three boots in size 43.", None)
        return "We have three boots in size 43."


chat_api.CallCenterAgent = FakeAgent
server = chat_api.ChatServer(("127.0.0.1", 0), "secret")
threading.Thread(target=server.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{server.server_address[1]}/chat"


def post(body: dict):
    request = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer secret"})
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.headers.get("Content-Type"), response.read().decode()


content_type, body = post({"session_id": "s1", "message": "boots size 43?", "stream": True})
lines = [json.loads(line) for line in body.splitlines() if line.strip()]
check("streamed: newline-delimited JSON", content_type == "application/x-ndjson")
check("streamed: progress lines with the text so far and the tool",
      lines[0] == {"type": "progress", "text": "", "tool": "search_catalogue"}
      and lines[2]["text"] == "We have three boots in size 43.")
check("streamed: it ends with the usual reply",
      lines[-1]["type"] == "done" and lines[-1]["status"] == 200 and lines[-1]["reply"] == "We have three boots in size 43."
      and lines[-1]["session_id"] == "s1" and lines[-1]["turns"] == 1)
session = chat_api.STORE.get_or_create("s1", "customer", True, None, None, False)[0]
check("one model turn for a new session: metadata and first message together",
      len(session.agent.turns) == 1 and session.agent.turns[0].endswith("The customer's first message:\nboots size 43?"))

post({"session_id": "s1", "message": "and gloves?", "stream": True})
check("a later message is sent as it is", session.agent.turns[-1] == "and gloves?")

content_type, body = post({"session_id": "s2", "message": "please fail", "stream": True})
last = json.loads(body.splitlines()[-1])
check("streamed failure: an error line, not a broken stream",
      last["type"] == "error" and last["status"] == 500 and "RuntimeError" in last["error"])

content_type, body = post({"session_id": "s3", "message": "boots?"})
check("not asked to stream: one JSON reply, as before",
      content_type == "application/json" and json.loads(body)["reply"] == "We have three boots in size 43.")

server.shutdown()
print(f"\n{len(failures)} failure(s)")
sys.exit(1 if failures else 0)
