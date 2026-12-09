"""Offline checks for model_health (/healthz) - no network, no model.

    .venv/bin/python model_health_checks.py

What each service reports so the CRM's System Health can tell a refused key
or failing drafts from a quiet day: the kind of a Claude error, calls counted
by CallCenterAgent.send, a key changed in .env without a restart, the Trengo
service's draft outcomes, and the chat API's /healthz carrying all of it.
PASS/FAIL per check; exit code 0 = all passed.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import urllib.request
from types import SimpleNamespace

os.environ["ANTHROPIC_API_KEY"] = "sk-ant-current-key"
os.environ.pop("CRM_API_BASE_URL", None)

import anthropic  # noqa: E402
try:  # the SDK's own HTTP library: httpx2 in newer SDKs, httpx before
    import httpx2 as httpx  # noqa: E402
except ImportError:  # pragma: no cover
    import httpx  # noqa: E402

import agent  # noqa: E402
import chat_api  # noqa: E402
import model_health  # noqa: E402

failures: list[str] = []


def check(label: str, ok) -> None:
    print(("PASS " if ok else "FAIL ") + label)
    if not ok:
        failures.append(label)


def api_error(cls, status: int, message: str):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls(f"Error code: {status}", response=httpx.Response(status, request=request),
               body={"type": "error", "error": {"type": "x", "message": message}})


# -- kinds ---------------------------------------------------------------------------------
check("a refused key is 'auth'", model_health.kind_of(api_error(anthropic.AuthenticationError, 401, "invalid x-api-key")) == "auth")
check("no credit is 'billing'", model_health.kind_of(api_error(anthropic.BadRequestError, 400,
      "Your credit balance is too low to access the Anthropic API.")) == "billing")
check("overloaded", model_health.kind_of(api_error(anthropic.InternalServerError, 529, "Overloaded")) == "overloaded")
check("rate limit", model_health.kind_of(api_error(anthropic.RateLimitError, 429, "rate limited")) == "rate_limit")
check("a timeout is 'network'",
      model_health.kind_of(anthropic.APITimeoutError(request=httpx.Request("POST", "https://api.anthropic.com"))) == "network")


# -- CallCenterAgent.send counts its calls ---------------------------------------------------
class Runner:
    def __init__(self, error=None):
        self.error = error

    def __iter__(self):
        if self.error:
            raise self.error
        yield SimpleNamespace(content=[SimpleNamespace(type="text", text="Hello!")], stop_reason="end_turn")

    def generate_tool_call_response(self):
        return None


class Client:
    def __init__(self):
        self.error = None
        self.beta = SimpleNamespace(messages=SimpleNamespace(tool_runner=lambda **kwargs: Runner(self.error)))


model_health.reset()
client = Client()
bot = agent.CallCenterAgent(client=client)
client.error = api_error(anthropic.AuthenticationError, 401, "invalid x-api-key")
for _ in range(2):
    try:
        bot.send("Hi")
        check("a refused call still raises", False)
    except anthropic.AuthenticationError:
        pass
state = model_health.snapshot()["model"]
check("failed calls are counted, with Anthropic's short message",
      state["failures_in_row"] == 2 and state["error_kind"] == "auth" and state["error"] == "invalid x-api-key"
      and state["ok_at"] is None and state["calls"] == 2)

client.error = None
check("a good call answers", bot.send("Hi again") == "Hello!")
state = model_health.snapshot()["model"]
check("a good call clears the run of failures, keeping the last error",
      state["failures_in_row"] == 0 and state["ok_at"] and state["error_kind"] == "auth" and state["failures"] == 2)

client.error = RuntimeError("a bug of ours")
try:
    bot.send("Hi")
except RuntimeError:
    pass
check("only Claude's errors count as Claude failing", model_health.snapshot()["model"]["failures_in_row"] == 0)

# -- key changed in .env without a restart ---------------------------------------------------
with tempfile.TemporaryDirectory() as folder:
    path = os.path.join(folder, ".env")
    os.environ["AGENT_ENV_FILE"] = path
    check("no .env file: unknown", model_health.key_changed() is None)
    with open(path, "w") as f:
        f.write("TRENGO_API_KEY=x\nANTHROPIC_API_KEY=sk-ant-current-key\n")
    check("same key: not changed", model_health.key_changed() is False)
    with open(path, "w") as f:
        f.write('# rotated\nexport ANTHROPIC_API_KEY="sk-ant-new-key"\n')
    check("a new key on disk: changed", model_health.key_changed() is True)
    snap = json.dumps(model_health.snapshot())
    check("the snapshot never carries a key", "sk-ant" not in snap)
    with open(path, "w") as f:
        f.write("TRENGO_API_KEY=x\n")
    check("no key in .env: unknown", model_health.key_changed() is None)
    os.environ.pop("AGENT_ENV_FILE")

# -- the Trengo service's drafts ------------------------------------------------------------
model_health.reset()
check("no drafts yet: no work section", "work" not in model_health.snapshot())
for ok in (True, False, False, False):
    model_health.record_work(ok)
work = model_health.snapshot()["work"]
check("drafts: errors in a row and the last hour",
      work["errors_in_row"] == 3 and work["last_hour"] == 4 and work["errors_last_hour"] == 3 and work["ok_at"])
model_health.record_work(True)
check("a draft clears the run of errors", model_health.snapshot()["work"]["errors_in_row"] == 0)

# -- /healthz carries it, without a token ---------------------------------------------------
model_health.reset()
model_health.record_model_error(api_error(anthropic.AuthenticationError, 401, "invalid x-api-key"))
server = chat_api.ChatServer(("127.0.0.1", 0), "secret")
threading.Thread(target=server.serve_forever, daemon=True).start()
with urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/healthz", timeout=5) as response:
    health = json.loads(response.read())
server.shutdown()
check("chat API /healthz: up, with its Claude calls",
      health["ok"] is True and health["service"] == "chat" and health["model"]["error_kind"] == "auth"
      and health["model"]["failures_in_row"] == 1 and "started_at" in health and "key_changed" in health)

print(f"\n{len(failures)} failure(s)")
sys.exit(1 if failures else 0)
