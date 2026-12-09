"""Offline checks for the memory brief - no network, no model.

    .venv/bin/python memory_brief_checks.py

The first message of a conversation carries what the agent's memory holds,
so it doesn't spend model calls viewing it (two of a Trengo draft's three or
four on 2026-12-09, for an empty notebook). Checks: empty / small / large
notebooks, other agents' notebooks kept out of the shared one, the brief on
the first turn only, the switch, and a notebook that can't be read.
PASS/FAIL per check; exit code 0 = all passed.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(tempfile.mkdtemp())
os.environ["MEMORY_DIR"] = str(ROOT)
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-test")
os.environ.pop("CRM_API_BASE_URL", None)

import agent  # noqa: E402
import memory_store  # noqa: E402

failures: list[str] = []


def check(label: str, ok) -> None:
    print(("PASS " if ok else "FAIL ") + label)
    if not ok:
        failures.append(label)


shared = memory_store.FileMemoryTool()
own = agent.memory_tool_for({"slug": "anb-motorsports", "memory_scope": "own"}, read_only=True)

# -- empty ----------------------------------------------------------------------------------
brief = shared.brief()
check("an empty notebook says so, and not to view it",
      brief.startswith(memory_store.BRIEF_HEADING) and "is empty" in brief and "don't view it" in brief)

# -- other agents' notebooks stay out of the shared one -------------------------------------
(ROOT / "agents" / "anb-motorsports").mkdir(parents=True, exist_ok=True)
(ROOT / "agents" / "anb-motorsports" / "customers.md").write_text("Rami prefers WhatsApp.", encoding="utf-8")
check("the shared notebook leaves out agents/", "is empty" in shared.brief() and "Rami" not in shared.brief())
own_brief = own.brief()
check("an agent's own notebook shows its files whole",
      "--- /memories/customers.md ---" in own_brief and "Rami prefers WhatsApp." in own_brief
      and "don't need to view it" in own_brief)


def command(**kwargs):
    return SimpleNamespace(view_range=None, **kwargs)


check("the shared tool lists no agents/ and can't open one",
      "is empty" in shared.view(command(path="/memories"))
      and shared.view(command(path="/memories/agents/anb-motorsports/customers.md")).startswith("Error")
      and shared.view(command(path="/memories/agents")).startswith("Error"))
check("nor write, move or delete there",
      shared.create(command(path="/memories/agents/anb-motorsports/x.md", file_text="x")).startswith("Error")
      and shared.delete(command(path="/memories/agents/anb-motorsports")).startswith("Error")
      and shared.rename(command(old_path="/memories/agents/anb-motorsports/customers.md",
                                new_path="/memories/stolen.md")).startswith("Error")
      and (ROOT / "agents" / "anb-motorsports" / "customers.md").exists())
check("the agent itself still reads its own notes",
      "Rami prefers WhatsApp." in own.view(command(path="/memories/customers.md")))

# -- small: shown whole ---------------------------------------------------------------------
(ROOT / "learnings.md").write_text("Nahr El Mot is closed on Saturdays.\n", encoding="utf-8")
(ROOT / "issues.md").write_text("", encoding="utf-8")
brief = shared.brief()
check("small files are shown whole, in order, an empty one marked",
      brief.index("--- /memories/issues.md ---") < brief.index("--- /memories/learnings.md ---")
      and "(empty file)" in brief and "Nahr El Mot is closed on Saturdays." in brief)

# -- large: names only ----------------------------------------------------------------------
for i in range(45):
    (ROOT / f"note-{i:02d}.md").write_text("x" * 300, encoding="utf-8")
brief = shared.brief()
check("too much to show: names and sizes only, capped",
      "too long to show here" in brief and "/memories/learnings.md (" in brief
      and "Nahr El Mot" not in brief and "... and 7 more" in brief)
check("the limit is a setting", "Nahr El Mot" in shared.brief(max_bytes=10**6))
for i in range(45):
    (ROOT / f"note-{i:02d}.md").unlink()


# -- the first turn only --------------------------------------------------------------------
class Runner:
    def __init__(self, seen):
        self.seen = seen

    def __iter__(self):
        yield SimpleNamespace(content=[SimpleNamespace(type="text", text="Hello!")], stop_reason="end_turn")

    def generate_tool_call_response(self):
        return None


class Client:
    def __init__(self):
        self.seen = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(tool_runner=self._runner))

    def _runner(self, **kwargs):
        self.seen.append([m["content"] for m in kwargs["messages"] if m["role"] == "user"])
        return Runner(self.seen)


client = Client()
bot = agent.CallCenterAgent(client=client, read_only=True)
bot.send("Hi, is the workshop open?")
bot.send("And on Saturday?")
first, second = bot.messages[0]["content"], bot.messages[2]["content"]
check("the first message carries the brief, then the customer's words",
      first.startswith(memory_store.BRIEF_HEADING) and first.endswith("\n\nHi, is the workshop open?")
      and "Nahr El Mot is closed on Saturdays." in first)
check("later messages don't", second == "And on Saturday?")

memory_store.BRIEF_ENABLED = False
quiet = agent.CallCenterAgent(client=Client(), read_only=True)
quiet.send("Hi")
check("MEMORY_BRIEF=0 switches it off", quiet.messages[0]["content"] == "Hi")
memory_store.BRIEF_ENABLED = True


class Broken:
    def brief(self):
        raise OSError("disk gone")


broken = agent.CallCenterAgent(client=Client(), read_only=True)
broken.memory = Broken()
broken.send("Hi")
check("a notebook that can't be read never blocks the turn", broken.messages[0]["content"] == "Hi")

print(f"\n{len(failures)} failure(s)")
sys.exit(1 if failures else 0)
