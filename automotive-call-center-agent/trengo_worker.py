"""Trengo worker: answer customers on Trengo tickets with the call center agent.

Polls open Trengo tickets, and whenever the newest message on a ticket is
from the customer, runs the full conversation through ``CallCenterAgent``
(same tools: CRM, scheduling, recalls, manuals, leads, escalation) and
posts the reply back on the ticket.

    export ANTHROPIC_API_KEY=...
    export TRENGO_API_KEY=...
    python trengo_worker.py            # poll forever
    python trengo_worker.py --once     # one poll cycle (for cron/testing)

Polling needs no public URL, so it runs anywhere. If you prefer push over
poll, point a Trengo webhook for inbound messages at a small HTTP endpoint
that calls ``TrengoWorker.handle_ticket(ticket_id)`` - the per-ticket logic
is the same either way.

Replies are deduplicated two ways: a ticket is only answered when its
latest message is inbound (so it never answers itself), and the id of the
last inbound message answered per ticket is persisted to a state file so
restarts don't double-reply.

Which agent answers a ticket, and how, is decided per inbox by the CRM's
deployments (deployments.py): an inbox with no deployment is left to the
team. Without a CRM there are no deployments and the built-in default agent
answers every ticket, as the template always did.

- **Assist** drafts the reply for an advisor to review and send - nothing
  reaches the customer, nothing is handed over. Each draft starts a fresh
  read-only agent fed the whole ticket, so it sees what the advisors actually
  sent. The deployment's **delivery** decides where the draft goes: an
  internal note on the ticket (``note``), or the CRM, which shows it in
  Trengo's sidebar app (``sidebar``) - one living suggestion per ticket, each
  draft answering everything since the team last wrote and replacing the
  last, since Trengo notes can't be edited or removed. A draft the CRM does
  not take is posted as a note instead. Needs TRENGO_NOTES_ENABLED=1.
- A deployment's **work_when** is ``owned`` (default: only tickets a team or
  a person owns - Trengo's chatbot runs its flows on unowned ones) or
  ``always``. An advisor's draft label ("AI Draft", relayed by the CRM as a
  forced ring) asks for a draft on any ticket of a deployed inbox, whatever
  its owner or mode; the label is removed afterwards, and the note's header
  says "on request" (the CRM reads both headers to measure draft use).
- Once a ticket is owned, Trengo's chatbot's automatic replies don't count as
  answers: its closing "we'll be in touch" leaves the customer waiting, so
  Assist drafts everything since a person last wrote, chatbot lines labelled.
  The CRM rings on TICKET_ASSIGNED for exactly that moment. Routine rings
  skip closed tickets.

Offline checks: ``python trengo_worker_checks.py``.
- **AutoPilot** answers the customer. Every turn runs with the ticket in
  agent_context; when the agent hands a ticket over (escalate_to_human
  re-assigns it to the handover team) the worker records it and never answers
  that ticket again - the team owns it. Needs TRENGO_REPLIES_ENABLED=1, and
  runs as Assist without it.

Voice notes, photos, videos and files never reach the model: the agent can
only read text, and a voice note is usually the whole request. In AutoPilot
the worker re-assigns such a ticket to the handover team itself, with a note
saying what was sent, and posts nothing; in Assist it drafts nothing, since
the advisor has to open the file anyway.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import agent_config
import agent_context
import deployments
import trengo
from agent import CallCenterAgent, agent_for, channel_kind, local_now, local_time_label

POLL_SECONDS = float(os.environ.get("TRENGO_POLL_SECONDS", "20"))
TICKET_STATUS = os.environ.get("TRENGO_TICKET_STATUS", "OPEN")
# How much prior ticket history to replay when this worker first sees a ticket.
MAX_TRANSCRIPT_MESSAGES = 30

MODE_ASSIST = "assist"
MODE_AUTOPILOT = "autopilot"
# When a deployment works a ticket: "owned" waits for a team or a person to
# own it (Trengo's chatbot runs its service flows on unowned tickets);
# "always" works every customer message.
WORK_WHEN_OWNED = "owned"
WORK_WHEN_ALWAYS = "always"
# Where an Assist draft goes: an internal note, or the CRM's Trengo sidebar app.
DELIVERY_NOTE = "note"
DELIVERY_SIDEBAR = "sidebar"
ASSIST_HEADER = "🤖 AI draft (Assist) - review before sending"
# A draft an advisor asked for with the draft label. The CRM reads both
# headers to measure how drafts are used - keep the "🤖 AI draft (Assist" start.
ASSIST_HEADER_ON_REQUEST = "🤖 AI draft (Assist, on request) - review before sending"
ASSIST_HEADER_PREFIX = "🤖 AI draft (Assist"
# A customer whose newest message is younger than this is still writing: the
# draft waits for the pause, by Trengo's own timestamps - a ring can race the
# CRM's webhook and arrive with the customer mid-burst - but never past the cap.
QUIET_SECONDS = float(os.environ.get("TRENGO_QUIET_SECONDS", "8"))
MAX_WAIT_SECONDS = float(os.environ.get("TRENGO_MAX_WAIT_SECONDS", "30"))
# Trengo's API times carry no offset: they are the account's local time.
TRENGO_TZ = ZoneInfo(os.environ.get("TRENGO_TIMEZONE", "Europe/Amsterdam"))
ASSIST_INSTRUCTIONS = (
    "Assist mode: an ANB advisor copies your reply and sends it to the customer as it is, so write "
    "only the message to the customer, exactly as it should reach them, on behalf of ANB's team - "
    "do not introduce yourself or sign with a name, and never add a note, summary or lead details "
    "for the advisor. You cannot create leads here: when you would, make sure your reply asks for "
    "whatever the team still needs; the advisor creates the lead from the conversation."
)


def _speaker(message: dict) -> str:
    """Who wrote a message, as the agent's transcript names them."""
    if trengo.is_inbound(message):
        return "Customer"
    return "Chatbot" if trengo.is_automated(message) else "Us"


def default_state_path() -> Path:
    configured = os.environ.get("TRENGO_STATE_FILE", "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parent / ".trengo_state.json"


def _log(text: str) -> None:
    print(f"[trengo] {text}", file=sys.stderr)


class TrengoWorker:
    def __init__(self, client: trengo.TrengoClient | None = None,
                 agent_factory=agent_for, state_path: Path | None = None,
                 dry_run: bool = False, routing=None, deliver=None):
        self.client = client or trengo.TrengoClient()
        # agent_for(slug) loads that CRM agent (the default when slug is None),
        # falling back to the built-in prompts when the CRM cannot be reached.
        self.agent_factory = agent_factory
        # channel id -> deployment, or None; no CRM means no deployments.
        self.routing = routing if routing is not None else (
            deployments.for_channel if agent_config.available() else None)
        # Sends a sidebar draft to the CRM; False when it did not arrive.
        self.deliver = deliver or deployments.deliver_draft
        self.dry_run = dry_run  # never post replies, assign tickets or update state; log instead
        self.state_path = state_path or default_state_path()
        self.agents: dict[str, CallCenterAgent] = {}  # live sessions, keyed by ticket id
        self.replied: dict[str, int] = {}
        self.handed_over: dict[str, dict] = {}  # ticket id -> {"team", "at"}
        # A "deferred" ticket's wait, for the webhook queue to try it again.
        self.defer_seconds: dict[str, float] = {}
        self._waiting_since: dict[str, float] = {}
        self._load_state()

    # -- state ---------------------------------------------------------------

    def _load_state(self) -> None:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.replied = {str(k): int(v) for k, v in data.get("replied", {}).items()}
        self.handed_over = {str(k): dict(v) for k, v in data.get("handed_over", {}).items()}

    def _save_state(self) -> None:
        try:
            self.state_path.write_text(
                json.dumps({"replied": self.replied, "handed_over": self.handed_over}, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            _log(f"could not persist state: {exc}")

    # -- per-ticket handling ---------------------------------------------------

    def _deployment(self, summary: dict) -> dict | None:
        """How this ticket's inbox is worked, or None when no agent works it.
        AutoPilot runs as Assist unless customer replies are switched on here."""
        if self.routing is None:
            return {"agent": None, "mode": MODE_AUTOPILOT, "work_when": WORK_WHEN_ALWAYS}
        deployment = self.routing(summary["channel_id"])
        if not deployment:
            return None
        if deployment.get("mode") == MODE_AUTOPILOT and not trengo.replies_enabled():
            return {**deployment, "mode": MODE_ASSIST}
        return deployment

    def _ticket_context(self, summary: dict, history: list[dict], assist: bool = False,
                        config: dict | None = None) -> str:
        """First user turn for a new agent session on this ticket: channel
        metadata plus a replay of any conversation that predates this worker."""
        # The channel's name carries its number, so the agent knows which
        # line the customer is already writing on.
        channel = " - ".join(filter(None, [summary["channel_type"], summary["channel_name"]])) or "messaging"
        lines = [
            f"[Ticket metadata - not written by the customer] Now ({local_time_label(config)}): {local_now(config)}. "
            f"Channel: Trengo {channel} (written conversation - reply in the customer's language, "
            "no greetings on every message, keep it brief).",
        ]
        if assist:
            lines.append(ASSIST_INSTRUCTIONS)
        if summary["contact_name"]:
            lines.append(f"Customer name on the ticket: {summary['contact_name']}.")
        if summary["contact_phone"]:
            lines.append(f"Phone number on the ticket: {summary['contact_phone']}.")
        if summary["subject"]:
            lines.append(f"Ticket subject: {summary['subject']}.")
        if history:
            lines.append("\nConversation so far (oldest first):")
            for message in history[-MAX_TRANSCRIPT_MESSAGES:]:
                who = _speaker(message)
                text = trengo.message_text(message)
                if text:
                    lines.append(f"{who}: {text}")
        return "\n".join(lines)

    def _unanswered(self, ticket_id: str, visible: list[dict], past_automated: bool = False,
                    whole_run: bool = False) -> list[dict]:
        """The customer's messages since our last one that the agent has not
        answered yet, oldest first. With `whole_run`, the ones it drafted
        before count too: everything since the team last wrote.

        With `past_automated` (the ticket is owned - the chatbot is done) the
        chatbot's automatic replies do not count as answers: its closing "a
        colleague will contact you" leaves the customer's request open, so
        the run reaches back to the last message a person (or the API) sent,
        chatbot lines included as context."""
        answered = -1 if whole_run else self.replied.get(ticket_id, -1)
        run: list[dict] = []
        for message in reversed(visible):
            message_id = int(message.get("id") or 0)
            if message_id and message_id <= answered:
                break
            if not trengo.is_inbound(message) and not (past_automated and trengo.is_automated(message)):
                break
            run.append(message)
        run.reverse()
        while run and not trengo.is_inbound(run[0]):
            run.pop(0)  # starts with the customer
        return run if any(trengo.is_inbound(m) for m in run) else []

    def _hand_over_media(self, ticket_id: str, latest: dict, kinds: list[str], slug: str | None) -> str | None:
        """Hand the ticket to the team because the customer sent something
        the agent cannot open. Returns the outcome, or None when the agent
        has no handover team - then the agent answers as usual."""
        agent = self.agents.get(ticket_id) or self.agent_factory(slug)
        handover = (getattr(agent, "config", None) or {}).get("handover") or {}
        team_id = handover.get("trengo_team_id")
        if not team_id:
            _log(f"ticket {ticket_id}: customer sent {', '.join(kinds)} but the agent has no handover team")
            return None
        team = handover.get("trengo_team_name") or f"team {team_id}"
        note = ("AI agent handover (normal)\n"
                f"The customer sent: {', '.join(kinds)}. The AI agent can only read text, "
                "so a colleague needs to open it and continue this conversation.")

        if self.dry_run:
            _log(f"ticket {ticket_id}: DRY RUN - would hand over to {team}: {', '.join(kinds)}")
            return "handed_over"

        result = self.client.assign_ticket(ticket_id, int(team_id), note)
        if isinstance(result, dict) and "error" in result:
            _log(f"ticket {ticket_id}: could not hand over: {result['error']}")
            return "error"

        self._record_handover(ticket_id, team, int(latest.get("id") or 0), ", ".join(kinds))
        return "handed_over"

    def _mark_answered(self, ticket_id: str, message_id: int) -> None:
        if self.dry_run:
            return
        if message_id:
            self.replied[ticket_id] = message_id
        self._save_state()

    @staticmethod
    def _assist_note(draft: str, handed_to: str | None, handover_note: str, on_request: bool = False) -> str:
        """The internal note an advisor sees: the reply to send, and where the
        agent would have handed the conversation over, with its reason."""
        parts = [draft.strip()] if draft.strip() else []
        if handed_to:
            first, _, reason = handover_note.partition("\n")
            priority = first[first.find("(") + 1:first.find(")")] if "(" in first else "normal"
            label = f"↪ Would hand over to {handed_to}" + (f" ({priority})" if priority != "normal" else "")
            parts.append(label + (f":\n{reason.strip()}" if reason.strip() else "."))
        header = ASSIST_HEADER_ON_REQUEST if on_request else ASSIST_HEADER
        return f"{header}\n\n" + "\n\n".join(parts) if parts else ""

    @staticmethod
    def _last_customer_run(visible: list[dict], past_automated: bool = False) -> list[dict]:
        """The customer's latest run of messages, even if we replied after it -
        what an advisor asking for a draft wants answered. With
        `past_automated`, chatbot lines inside the run don't end it."""
        end = next((i for i in range(len(visible) - 1, -1, -1) if trengo.is_inbound(visible[i])), None)
        if end is None:
            return []
        start = end
        while start > 0 and (trengo.is_inbound(visible[start - 1])
                             or (past_automated and trengo.is_automated(visible[start - 1]))):
            start -= 1
        while not trengo.is_inbound(visible[start]):
            start += 1
        return visible[start:end + 1]

    @staticmethod
    def _age_seconds(message: dict) -> float | None:
        """How long ago Trengo received the message; None when it has no time."""
        try:
            created = datetime.strptime(str(message.get("created_at") or "")[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
        return (datetime.now(timezone.utc) - created.replace(tzinfo=TRENGO_TZ)).total_seconds()

    def _still_typing(self, ticket_id: str, newest: dict) -> float:
        """Seconds to wait for the customer to pause before drafting; 0 to draft now."""
        age = self._age_seconds(newest)
        if age is None or age >= QUIET_SECONDS:
            self._waiting_since.pop(ticket_id, None)
            return 0.0
        since = self._waiting_since.setdefault(ticket_id, time.monotonic())
        left = MAX_WAIT_SECONDS - (time.monotonic() - since)
        if left <= 0:
            self._waiting_since.pop(ticket_id, None)
            return 0.0
        return max(1.0, min(QUIET_SECONDS - age, left))

    @staticmethod
    def _unsent_drafts(messages: list[dict]) -> list[str]:
        """Our Assist drafts posted since a person last replied - the advisor
        has them but has not sent anything yet. Bodies only, newest last."""
        last_reply = max((i for i, m in enumerate(messages) if not trengo.is_internal_note(m)
                          and not trengo.is_inbound(m) and not trengo.is_automated(m)), default=-1)
        drafts = []
        for message in messages[last_reply + 1:]:
            text = trengo.message_text(message)
            if trengo.is_internal_note(message) and text.startswith(ASSIST_HEADER_PREFIX):
                body = text.partition("\n")[2].split("↪ Would hand over to", 1)[0].strip()
                if body and not body.startswith("No draft"):
                    drafts.append(body)
        return drafts[-2:]

    def _assist(self, ticket_id: str, summary: dict, messages: list[dict], deployment: dict,
                draft_label: str = "") -> str:
        """Draft the reply to the customer's unanswered messages as an internal
        note. Nothing reaches the customer, nothing is handed over, nothing is
        written to the CRM - the advisor decides.

        With `draft_label` an advisor asked for this draft (the "AI Draft"
        label): the customer's latest messages are drafted even if they were
        drafted or answered before, and the label is taken off afterwards so
        it can be used again."""
        visible = [m for m in messages if not trengo.is_internal_note(m)]
        past_automated = bool(summary.get("owned"))
        sidebar = deployment.get("delivery") == DELIVERY_SIDEBAR
        unanswered = (self._last_customer_run(visible, past_automated) if draft_label
                      else self._unanswered(ticket_id, visible, past_automated))
        customer = [m for m in unanswered if trengo.is_inbound(m)]
        if not any(trengo.message_text(m) or trengo.media_kind(m) for m in customer):
            if draft_label:
                self._clear_label(ticket_id, summary, draft_label)
            return "skipped"  # nothing new from the customer, or an advisor already replied
        latest_id = max(int(m.get("id") or 0) for m in unanswered)

        # Still writing: one draft for the whole burst, once they pause. An
        # advisor's label request is drafted at once.
        if not draft_label and (wait := self._still_typing(ticket_id, customer[-1])) > 0:
            self.defer_seconds[ticket_id] = wait
            return "deferred"

        kinds = list(dict.fromkeys(kind for kind in map(trengo.media_kind, customer) if kind))
        if sidebar and not draft_label:
            # One living suggestion: it replaces the last one in the sidebar,
            # so it answers everything since the team last wrote.
            unanswered = self._unanswered(ticket_id, visible, past_automated, whole_run=True)
            customer = [m for m in unanswered if trengo.is_inbound(m)]
        if kinds:
            # The advisor has to open it anyway; a draft could only guess.
            self._mark_answered(ticket_id, latest_id)
            _log(f"ticket {ticket_id}: no draft - customer sent {', '.join(kinds)}")
            if draft_label and not self.dry_run:
                # Asked for: say why there is none rather than stay silent.
                self.client.add_note(ticket_id, f"{ASSIST_HEADER_ON_REQUEST}\n\nNo draft: the customer's latest message is a "
                                                f"{' and '.join(kinds)}, which I can't open.")
                self._clear_label(ticket_id, summary, draft_label)
            return "skipped"

        start = next(i for i, m in enumerate(visible) if m is unanswered[0])
        history = [m for m in visible[:start] if trengo.message_text(m)]
        if len(customer) == len(unanswered):
            new_heading = "New message from the customer:"
            new = "\n".join(text for text in map(trengo.message_text, unanswered) if text)
        else:
            # The chatbot answered in between: keep who said what.
            new_heading = ("New messages since a person last replied (Trengo's chatbot answered "
                           "automatically in between; the customer still needs a reply):")
            new = "\n".join(f"{_speaker(m)}: {trengo.message_text(m)}" for m in unanswered if trengo.message_text(m))
        # Asked for after an advisor already answered: what they wrote since.
        since = [f"{_speaker(m)}: {trengo.message_text(m)}" for m in visible[start + len(unanswered):]
                 if trengo.message_text(m)]
        try:
            # A fresh agent per draft, fed the whole ticket: between drafts the
            # advisors may have written anything, and that is what it must see.
            agent = self.agent_factory(deployment.get("agent"), read_only=True, handover_rehearsal=True,
                                       channel=channel_kind(summary["channel_type"]))
            user_turn = (f"{self._ticket_context(summary, history, assist=True, config=getattr(agent, 'config', None))}\n\n"
                         f"{new_heading}\n{new}")
            if since:
                user_turn += ("\n\nSince then:\n" + "\n".join(since)
                              + "\nDraft the next reply, building on what the team already said.")
            # Notes cannot be edited or removed in Trengo, so a follow-up draft
            # adds to the one the advisor already has instead of repeating it.
            # A sidebar draft replaces the last one instead.
            earlier = [] if draft_label or sidebar else self._unsent_drafts(messages)
            if earlier:
                user_turn += ("\n\nYour earlier draft(s) on this ticket, posted as internal notes since we last "
                              "replied - the advisor has them but has not sent anything yet:\n---\n"
                              + "\n---\n".join(earlier) + "\n---\n"
                              "Write only what the customer's new message needs on top of that: no greeting, "
                              "nothing the earlier draft already says. The advisor may send both, one after the other.")
            with agent_context.conversation(
                agent_slug=getattr(agent, "agent_slug", None),
                agent_config=getattr(agent, "config", None),
                trengo_ticket_id=ticket_id,
                trengo_dry_run=True,  # a rehearsal: the ticket is never re-assigned
            ):
                started = time.monotonic()
                draft = agent.send(user_turn)
                model_seconds = time.monotonic() - started
                # One assistant message per API call (tool round-trips included).
                model_calls = sum(1 for m in getattr(agent, "messages", []) if isinstance(m, dict) and m.get("role") == "assistant")
                handed_to = agent_context.handed_over()
                handover_note = agent_context.handover_note()
        except Exception as exc:
            _log(f"ticket {ticket_id}: draft failed ({exc.__class__.__name__}: {exc})")
            return "error"

        note = self._assist_note(draft, handed_to, handover_note, on_request=bool(draft_label))
        if not note:
            _log(f"ticket {ticket_id}: agent produced no draft")
            return "error"

        if self.dry_run:
            _log(f"ticket {ticket_id}: DRY RUN - would {'send to the sidebar' if sidebar else 'note'}: {note[:200]}")
            return "drafted"

        where = "note"
        if sidebar and self.deliver(self._sidebar_draft(ticket_id, summary, deployment, draft, handed_to,
                                                        handover_note, new, bool(draft_label))):
            where = "sidebar"
        else:
            if sidebar:
                _log(f"ticket {ticket_id}: the CRM did not take the draft - posting it as a note")
            result = self.client.add_note(ticket_id, note)
            if isinstance(result, dict) and "error" in result:
                _log(f"ticket {ticket_id}: could not post the draft: {result['error']}")
                return "error"

        self._mark_answered(ticket_id, latest_id)
        if draft_label:
            self._clear_label(ticket_id, summary, draft_label)
        _log(f"ticket {ticket_id}: drafted to the {where} ({len(draft.strip())} chars"
             f"{', handover suggested' if handed_to else ''}{', on request' if draft_label else ''}; "
             f"model {model_seconds:.1f}s over {model_calls} call(s))")
        return "drafted"

    @staticmethod
    def _sidebar_draft(ticket_id: str, summary: dict, deployment: dict, draft: str, handed_to: str | None,
                       handover_note: str, answering: str, on_request: bool) -> dict:
        """What the CRM records and the sidebar shows: the reply, the customer
        lines it answers, and where the agent would have handed over."""
        reason = ""
        if handed_to:
            first, _, rest = handover_note.partition("\n")
            priority = first[first.find("(") + 1:first.find(")")] if "(" in first else "normal"
            reason = (f"{priority.capitalize()} priority. " if priority != "normal" else "") + rest.strip()
        return {
            "draft_id": uuid.uuid4().hex[:24],
            "ticket_id": ticket_id,
            "channel_id": str(summary.get("channel_id") or ""),
            "agent": deployment.get("agent"),
            "draft": draft.strip(),
            "customer_message": answering,
            "handover_team": handed_to or None,
            "handover_reason": reason or None,
            "on_request": on_request,
        }

    def _clear_label(self, ticket_id: str, summary: dict, label: str) -> None:
        """Take the advisor's draft label off, so adding it again asks again."""
        label_id = (summary.get("labels") or {}).get(label.strip().lower())
        if label_id is None or self.dry_run:
            return
        result = self.client.remove_label(ticket_id, label_id)
        if isinstance(result, dict) and "error" in result:
            _log(f"ticket {ticket_id}: could not remove the {label!r} label: {result['error']}")

    def handle_ticket(self, ticket: dict, draft_label: str = "") -> str:
        """Process one ticket; returns what happened (for logs/tests):
        'replied', 'drafted', 'handed_over', 'skipped', or 'error'.

        `draft_label` is set when an advisor asked for a draft with that
        Trengo label: it is drafted as an internal note whoever owns the
        ticket, and whatever the inbox's mode - an advisor asked for a draft,
        not for the customer to be answered."""
        summary = trengo.ticket_summary(ticket)
        ticket_id = str(summary["ticket_id"])
        deployment = self._deployment(summary)
        if deployment is None:
            return "skipped"  # no agent works this inbox
        if (deployment.get("work_when", WORK_WHEN_OWNED) == WORK_WHEN_OWNED
                and not summary["owned"] and not draft_label):
            return "skipped"  # nobody owns it yet - Trengo's chatbot may be running a flow
        if ticket_id in self.handed_over and not draft_label:
            return "skipped"  # handed to the team - never answered by the agent again
        if str(summary["status"]).upper() == "CLOSED" and not draft_label:
            return "skipped"  # closed - e.g. a survey the chatbot finished, then assigned

        messages = self.client.get_messages(ticket_id)
        if isinstance(messages, dict):
            _log(f"ticket {ticket_id}: {messages.get('error', 'unexpected response')}")
            return "error"

        if deployment.get("mode") == MODE_ASSIST or draft_label:
            return self._assist(ticket_id, summary, messages, deployment, draft_label)

        slug = deployment.get("agent")

        # A voice note or photo goes straight to the team - no model call.
        visible = [m for m in messages if not trengo.is_internal_note(m)]
        unanswered = self._unanswered(ticket_id, visible)
        kinds = list(dict.fromkeys(kind for kind in map(trengo.media_kind, unanswered) if kind))
        if kinds:
            outcome = self._hand_over_media(ticket_id, unanswered[-1], kinds, slug)
            if outcome:
                return outcome

        spoken = [m for m in messages if not trengo.is_internal_note(m) and trengo.message_text(m)]
        if not spoken or not trengo.is_inbound(spoken[-1]):
            return "skipped"  # nothing new from the customer

        latest = spoken[-1]
        latest_id = int(latest.get("id") or 0)
        if latest_id and self.replied.get(ticket_id, -1) >= latest_id:
            return "skipped"  # already answered this message

        agent = self.agents.get(ticket_id)
        try:
            if agent is None:
                agent = self.agent_factory(slug, channel=channel_kind(summary["channel_type"]))
                self.agents[ticket_id] = agent
                context = self._ticket_context(summary, spoken[:-1], config=getattr(agent, "config", None))
                user_turn = f"{context}\n\nNew message from the customer:\n{trengo.message_text(latest)}"
            else:
                user_turn = trengo.message_text(latest)
            config = getattr(agent, "config", None)
            with agent_context.conversation(
                agent_slug=getattr(agent, "agent_slug", None),
                agent_config=config,
                trengo_ticket_id=ticket_id,
                trengo_dry_run=self.dry_run,
            ):
                reply = agent.send(user_turn)
                handed_to = agent_context.handed_over()
        except Exception as exc:
            _log(f"ticket {ticket_id}: agent failed ({exc.__class__.__name__}: {exc})")
            self.agents.pop(ticket_id, None)  # fresh session next cycle
            return "error"

        if not reply.strip():
            _log(f"ticket {ticket_id}: agent produced no reply text")
            if not handed_to:
                return "error"
            # The ticket is already the team's: record it, or the next poll
            # would have the agent answer a conversation it handed over.
            if not self.dry_run:
                self._record_handover(ticket_id, handed_to, latest_id)
            return "handed_over"

        if self.dry_run:
            _log(f"ticket {ticket_id}: DRY RUN - would reply: {reply[:200]}")
            return "replied"

        result = self.client.send_message(ticket_id, reply)
        if isinstance(result, dict) and "error" in result:
            _log(f"ticket {ticket_id}: could not post reply: {result['error']}")
            return "error"

        if handed_to:
            self._record_handover(ticket_id, handed_to, latest_id)
        else:
            if latest_id:
                self.replied[ticket_id] = latest_id
            self._save_state()
        _log(f"ticket {ticket_id}: replied ({len(reply)} chars)")
        return "replied"

    def _record_handover(self, ticket_id: str, team: str, latest_id: int, reason: str = "") -> None:
        """The team owns the ticket from now on: never answer it again."""
        if latest_id:
            self.replied[ticket_id] = latest_id
        self.handed_over[ticket_id] = {"team": team, "at": datetime.now(timezone.utc).isoformat(),
                                       **({"reason": reason} if reason else {})}
        self.agents.pop(ticket_id, None)
        self._save_state()
        _log(f"ticket {ticket_id}: handed over to {team}" + (f" ({reason})" if reason else ""))

    def handle_ticket_id(self, ticket_id, draft_label: str = "") -> str:
        """Webhook entry point: process one ticket known only by id. Fetches
        the ticket for its metadata (falling back to a bare record if that
        fails - metadata only enriches the first turn) and runs the same
        latest-message-inbound / dedupe logic as polling."""
        ticket = self.client.get_ticket(ticket_id)
        if not isinstance(ticket, dict) or "error" in ticket or ticket.get("id") is None:
            ticket = {"id": ticket_id}
        return self.handle_ticket(ticket, draft_label=draft_label)

    # -- polling ---------------------------------------------------------------

    def poll_once(self) -> dict:
        stats = {"replied": 0, "drafted": 0, "handed_over": 0, "skipped": 0, "error": 0}
        tickets = self.client.list_tickets(status=TICKET_STATUS)
        if isinstance(tickets, dict):
            _log(tickets.get("error", "could not list tickets"))
            stats["error"] += 1
            return stats
        for ticket in tickets:
            outcome = self.handle_ticket(ticket)
            stats[outcome] += 1
        # Drop cached sessions for tickets that are no longer in the queue.
        open_ids = {str((t.get("id"))) for t in tickets}
        for stale in set(self.agents) - open_ids:
            del self.agents[stale]
        return stats

    def run(self) -> None:
        _log(f"watching Trengo tickets (status={TICKET_STATUS}, every {POLL_SECONDS:.0f}s)")
        while True:
            try:
                stats = self.poll_once()
                if stats["replied"] or stats["drafted"] or stats["handed_over"] or stats["error"]:
                    _log(f"cycle: {stats}")
            except Exception as exc:  # a bad cycle must not kill the worker
                _log(f"cycle failed ({exc.__class__.__name__}: {exc})")
            time.sleep(POLL_SECONDS)


def main() -> None:
    parser = argparse.ArgumentParser(description="Answer Trengo tickets with the call center agent")
    parser.add_argument("--once", action="store_true", help="run a single poll cycle and exit")
    args = parser.parse_args()
    if not (trengo.replies_enabled() or trengo.notes_enabled()):
        # Refuse before any model call: a worker that may neither reply nor
        # note must not even draft (it would spend tokens on nothing).
        print(f"{trengo.REPLIES_DISABLED} {trengo.NOTES_DISABLED}", file=sys.stderr)
        raise SystemExit(1)
    if not os.environ.get("TRENGO_API_KEY"):
        print("TRENGO_API_KEY is not set.", file=sys.stderr)
        raise SystemExit(1)
    worker = TrengoWorker()
    if args.once:
        print(json.dumps(worker.poll_once()))
    else:
        worker.run()


if __name__ == "__main__":
    main()
