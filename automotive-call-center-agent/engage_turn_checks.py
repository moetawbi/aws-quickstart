"""Offline checks for POST /engage/turn - no network, no model.

    .venv/bin/python engage_turn_checks.py

The agent is a fake that records what it was told. Covers the two modes:
"reply" (a journey's AI agent step answers the customer itself) and "draft"
(an advisor asks for a draft in Engage's reply box and sends it): who the
agent writes for, what context it gets (internal comments, the CRM card),
that drafts never create leads, and which conversations each mode accepts.
PASS/FAIL per check; exit code 0 = all passed.
"""

from __future__ import annotations

import os
import sys

os.environ.setdefault("ANTHROPIC_API_KEY", "test-not-used")
os.environ.pop("CRM_API_BASE_URL", None)

import chat_api  # noqa: E402

failures: list[str] = []


def check(label: str, ok) -> None:
    print(("PASS " if ok else "FAIL ") + label)
    if not ok:
        failures.append(label)


made: list[dict] = []


class FakeAgent:
    def __init__(self, persona=None, read_only=True, config=None, **kwargs):
        self.settings = {"persona": persona, "read_only": read_only, **kwargs}
        self.messages: list = []
        made.append(self.settings)

    def send(self, text, on_progress=None):
        self.settings["prompt"] = text
        return "The 450 SX-F is in stock at AED 45,000."


def turn(**payload) -> tuple[dict, dict]:
    made.clear()
    result = chat_api.engage_turn(payload, agent_factory=FakeAgent)
    return result, made[-1]


conversation = [
    {"from": "customer", "text": "Do you have the 450 SX-F?"},
    {"from": "note", "text": "VIP customer, offer the 5% discount"},
    {"from": "customer", "text": "And the price?"},
]

# -- reply mode (journeys): unchanged -----------------------------------------------------
result, agent = turn(agent="anb-motorsports", channel="whatsapp", conversation=conversation, may_create_leads=True)
check("reply: answers on its own", "what you write is sent to the customer as it is" in agent["prompt"])
check("reply: internal comments are never shown to a journey's agent", "VIP customer" not in agent["prompt"])
check("reply: lead creation as the step allows", agent["read_only"] is False)
check("reply: says which mode answered", result["mode"] == "reply" and result["reply"].startswith("The 450"))

try:
    turn(conversation=[{"from": "customer", "text": "hi"}, {"from": "team", "text": "Hello!"}])
    check("reply: refuses a conversation the team spoke last in", False)
except ValueError:
    check("reply: refuses a conversation the team spoke last in", True)

# -- draft mode (Engage's AI draft button) --------------------------------------------------
result, agent = turn(agent="anb-motorsports", channel="whatsapp", mode="draft", advisor="Rami Khoury",
                     conversation=conversation, may_create_leads=True,
                     crm=["CRM customer: Rami Haddad", "Vehicles: KTM 390 Duke 2024", "Customer stage: Active"])
prompt = agent["prompt"]
check("draft: written for the advisor to send under their own name",
      "Draft mode: Rami Khoury from the team" in prompt and "sent to the customer as it is" not in prompt)
check("draft: never creates leads, whatever is asked", agent["read_only"] is True)
check("draft: internal comments are context, marked never to quote",
      "Internal comment from the team (context only - never quote it to the customer): VIP customer" in prompt)
check("draft: the CRM card travels as CRM facts",
      "What the CRM shows about this customer" in prompt and "- Vehicles: KTM 390 Duke 2024" in prompt)
check("draft: answers the customer's latest messages", "Write the reply to the customer's latest message(s)." in prompt)
check("draft: a handover shows as a suggestion, the reply is still written",
      "still write the best reply to send now, and call escalate_to_human" in prompt)
check("draft: says which mode answered", result["mode"] == "draft")

result, agent = turn(mode="draft", conversation=[{"from": "customer", "text": "Thanks"}, {"from": "team", "text": "We'll call you tomorrow."}])
check("draft: a follow-up when the team wrote last", "The team wrote last: write the follow-up" in agent["prompt"])
check("draft: no advisor name falls back to a plain one", "Draft mode: An advisor from the team" in agent["prompt"])

result, agent = turn(mode="draft", conversation=conversation, crm=[f"line {i}" for i in range(30)])
check("draft: the CRM card is capped", "- line 11" in agent["prompt"] and "- line 12" not in agent["prompt"])

result, agent = turn(conversation=conversation, crm=["CRM customer: someone"])
check("reply: no CRM card (drafts only)", "What the CRM shows" not in agent["prompt"])

# -- handover inside Engage: Engage moves the conversation itself, no Trengo team needed -----
import json  # noqa: E402

import agent_context  # noqa: E402
import tools  # noqa: E402


class HandingOverAgent(FakeAgent):
    """Calls escalate_to_human the way the model would, during the turn."""

    def send(self, text, on_progress=None):
        self.settings["prompt"] = text
        self.settings["tool_result"] = json.loads(tools.escalate_to_human.func(
            reason="Wants a test ride on the 390 Adventure R, Saturday morning", priority="normal"))
        return "A colleague from Sales will confirm your Saturday test ride here shortly."


def engage_turn_with(config: dict | None, **payload) -> tuple[dict, dict]:
    made.clear()
    original = chat_api.agent_config.fetch_or_none
    chat_api.agent_config.fetch_or_none = lambda slug: config
    available = chat_api.agent_config.available
    chat_api.agent_config.available = lambda: True
    try:
        return chat_api.engage_turn(payload, agent_factory=HandingOverAgent), made[-1]
    finally:
        chat_api.agent_config.fetch_or_none = original
        chat_api.agent_config.available = available


engage_agent = {"slug": "anb-motorsports", "handover": {}}   # an Engage agent: no Trengo team
book = [{"from": "customer", "text": "I am Sami, please book the test ride"}]
result, agent = engage_turn_with(engage_agent, agent="anb-motorsports", channel="chat", team="Motorsports Sales", conversation=book)
check("handover: an Engage agent without a Trengo team can hand over",
      agent["tool_result"].get("handed_over") is True and result["handover"]
      and result["handover"]["team"] == "Motorsports Sales" and "test ride" in result["handover"]["note"])

result, agent = engage_turn_with(engage_agent, agent="anb-motorsports", channel="chat", conversation=book)
check("handover: without a team name it goes to 'the team'", result["handover"] and result["handover"]["team"] == "the team")

trengo_agent = {"slug": "call-center", "handover": {"trengo_team_id": 423113, "trengo_team_name": "ANB Call Center"}}
result, agent = engage_turn_with(trengo_agent, agent="call-center", channel="whatsapp", team="Motorsports Sales", conversation=book)
check("handover: in Engage the Engage team is named, never the Trengo one",
      result["handover"] and result["handover"]["team"] == "Motorsports Sales")

result, agent = engage_turn_with(engage_agent, agent="anb-motorsports", channel="chat", mode="draft", team="Motorsports Sales",
                                 conversation=book)
check("handover: a draft's handover comes back as the suggestion", result["handover"] and result["handover"]["team"] == "Motorsports Sales")

with agent_context.conversation(agent_config=engage_agent, trengo_ticket_id="990000001", trengo_dry_run=True):
    outside = json.loads(tools.escalate_to_human.func(reason="test"))
check("handover: a Trengo conversation still needs the agent's Trengo team",
      "No handover team is set" in outside.get("error", "") and agent_context.handed_over() is None)

try:
    turn(mode="draft", conversation=[{"from": "customer", "text": "  "}])
    check("draft: an empty conversation is refused", False)
except ValueError:
    check("draft: an empty conversation is refused", True)

print(f"\n{len(failures)} failure(s)")
sys.exit(1 if failures else 0)
