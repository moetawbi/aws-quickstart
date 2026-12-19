"""Offline checks for the structured handover summary and "drafts only" (Step D5) - no network, no model.

    .venv/bin/python handover_summary_checks.py

An agent whose CRM config carries ``handover_summary`` hands over only with a
reason written as those lines (``Label: value``, every one filled); the note
is rewritten in the config's order and the fields come back beside it, from
POST /engage/turn too. Agents without it hand over as before. An agent with
``drafts_only`` writes Inbox drafts and never answers a journey's customer.
PASS/FAIL per check; exit code 0 = all passed.
"""

from __future__ import annotations

import json
import os
import sys

os.environ.setdefault("ANTHROPIC_API_KEY", "test-not-used")
os.environ.pop("CRM_API_BASE_URL", None)

import agent_context  # noqa: E402
import chat_api  # noqa: E402
import handover_summary  # noqa: E402
import tools  # noqa: E402

failures: list[str] = []


def check(label: str, ok) -> None:
    print(("PASS " if ok else "FAIL ") + label)
    if not ok:
        failures.append(label)


FIELDS = [
    {"key": "parent", "label": "Parent", "hint": "the parent's name"},
    {"key": "child", "label": "Child", "hint": "the child's first name and age"},
    {"key": "asked", "label": "Asked", "hint": "what the parent wants"},
    {"key": "answered", "label": "Answered", "hint": "what you told them"},
    {"key": "open", "label": "Still open", "hint": "what they still wait for"},
    {"key": "next", "label": "Next step", "hint": "what the colleague should do"},
]
ACADEMY = {"slug": "valencia-parents", "handover": {}, "handover_summary": FIELDS}

GOOD = """Parent: Hala Mansour
**Child:** Omar, 9
- Asked: whether Omar can move to the Tuesday group
Answered: that groups are by age
  and level
Still open: a place in the Tuesday group
Next step: check places and reply to Hala"""

# -- parsing ----------------------------------------------------------------------------------
summary, missing = handover_summary.parse(GOOD, FIELDS)
check("parse: every line read, bullets and bold allowed, in the config's order",
      missing == [] and [item["key"] for item in summary] == ["parent", "child", "asked", "answered", "open", "next"]
      and summary[1]["value"] == "Omar, 9" and summary[2]["value"].startswith("whether Omar"))
check("parse: a line that starts no field continues the one before",
      summary[3]["value"] == "that groups are by age and level")
check("parse: labels match whatever their case; a repeated label keeps the first",
      handover_summary.parse("parent: A\nPARENT: B\nchild: C", FIELDS[:2])[0][0]["value"] == "A")
summary, missing = handover_summary.parse("Parent: Hala\nChild:\nAsked: a place", FIELDS)
check("parse: a label left empty or not written is missing",
      missing == ["Child", "Answered", "Still open", "Next step"])
check("fields: none in the config means none asked for", handover_summary.fields({"slug": "call-center"}) == []
      and handover_summary.fields(None) == [])


# -- escalate_to_human ------------------------------------------------------------------------
def escalate(config: dict | None, reason: str) -> tuple[dict, str | None, str, list]:
    with agent_context.conversation(agent_slug=(config or {}).get("slug"), agent_config=config,
                                    trengo_ticket_id="engage-check", trengo_dry_run=True, engage_team="Academy Front Desk"):
        result = json.loads(tools.escalate_to_human.func(reason=reason, priority="normal"))
        return result, agent_context.handed_over(), agent_context.handover_note(), agent_context.handover_summary()


result, team, note, summary = escalate(ACADEMY, "Omar's mum wants the Tuesday group")
check("tool: an academy agent's free-text reason is refused, naming the lines and what is missing",
      "error" in result and team is None and "Parent: the parent's name" in result["error"]
      and "Missing: Parent, Child, Asked, Answered, Still open, Next step" in result["error"]
      and "not given" in result["error"])

result, team, note, summary = escalate(ACADEMY, GOOD)
check("tool: with every line it hands over, the note in the config's order",
      result.get("handed_over") is True and team == "Academy Front Desk"
      and note == "AI agent handover (normal)\nParent: Hala Mansour\nChild: Omar, 9\nAsked: whether Omar can move to the Tuesday group\n"
                  "Answered: that groups are by age and level\nStill open: a place in the Tuesday group\nNext step: check places and reply to Hala")
check("tool: the summary comes back as fields", [item["label"] for item in summary][:2] == ["Parent", "Child"]
      and summary[0] == {"key": "parent", "label": "Parent", "value": "Hala Mansour"})

result, team, note, summary = escalate({"slug": "anb-motorsports", "handover": {}}, "Wants a test ride on Saturday")
check("tool: an agent without a summary hands over with its reason as before",
      result.get("handed_over") is True and note == "AI agent handover (normal)\nWants a test ride on Saturday" and summary == [])


# -- POST /engage/turn ------------------------------------------------------------------------
class Agent:
    made: list = []

    def __init__(self, persona=None, read_only=True, config=None, **kwargs):
        self.messages: list = []
        Agent.made.append(self)

    def send(self, text, on_progress=None):
        self.result = json.loads(tools.escalate_to_human.func(reason=GOOD, priority="normal"))
        return "Thank you, a colleague will confirm the Tuesday group here shortly."


def turn(config: dict, **payload) -> dict:
    original, available = chat_api.agent_config.fetch_or_none, chat_api.agent_config.available
    chat_api.agent_config.fetch_or_none = lambda slug: config
    chat_api.agent_config.available = lambda: True
    try:
        return chat_api.engage_turn(payload, agent_factory=Agent)
    finally:
        chat_api.agent_config.fetch_or_none, chat_api.agent_config.available = original, available


ask = [{"from": "customer", "text": "Can Omar move to the Tuesday group?"}]
result = turn(ACADEMY, agent="valencia-parents", channel="whatsapp", team="Academy Front Desk", conversation=ask, mode="draft")
check("turn: the handover carries its summary to the CRM",
      result["handover"]["team"] == "Academy Front Desk" and len(result["handover"]["summary"]) == 6
      and result["handover"]["summary"][4] == {"key": "open", "label": "Still open", "value": "a place in the Tuesday group"})

drafts_only = {**ACADEMY, "drafts_only": True}
Agent.made.clear()
refused = None
try:
    turn(drafts_only, agent="valencia-parents", channel="whatsapp", team="Academy Front Desk", conversation=ask)
except PermissionError as exc:
    refused = str(exc)
check("turn: a drafts-only agent never answers a journey's customer, and no model runs",
      refused is not None and "drafts only" in refused and Agent.made == [])
result = turn(drafts_only, agent="valencia-parents", channel="whatsapp", team="Academy Front Desk", conversation=ask, mode="draft")
check("turn: a drafts-only agent still writes Inbox drafts", result["mode"] == "draft" and result["reply"] != "")

print()
print("all passed" if not failures else f"{len(failures)} failed")
sys.exit(1 if failures else 0)
