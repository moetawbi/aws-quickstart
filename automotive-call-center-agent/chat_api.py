"""Chat API: talk to the agent from the CRM (or any HTTP client).

    export CHAT_API_TOKEN=$(openssl rand -hex 24)
    python chat_api.py         # listens on 127.0.0.1:8082 by default

Endpoints (JSON in, JSON out; every request must carry the token as
``Authorization: Bearer <CHAT_API_TOKEN>`` or ``X-Chat-Token``):

    GET    /healthz                     liveness + how this process's Claude calls went (model_health), no token
    GET    /chat/sessions               live sessions (id, persona, turns, age)
    POST   /chat                        send one message, get the reply
    POST   /engage/turn                 answer one turn of an Engage conversation (see engage_turn)
    DELETE /chat/{session_id}           end one session

POST /chat body::

    {"session_id": "crm-42",        # optional; generated when omitted
     "persona": "internal",         # customer | internal   (default customer)
     "read_only": true,             # optional; defaults per persona
     "handover": "dry_run",         # optional; customer persona only - see below
     "message": "what do we know about 70200605?",
     "context": {"user_name": "Moe Tawbi", "user_role": "sales_manager",
                 "channel": "WhatsApp Call Center (+961 79 111 423)"}}  # channel: customer persona

Response::

    {"session_id": "crm-42", "persona": "internal", "read_only": true,
     "reply": "...", "tools_used": ["lookup_customer"], "turns": 3, "new_session": false,
     "handover": null}              # or {"team": ..., "note": ...} when rehearsed

``"handover": "dry_run"`` is the eval's handover rehearsal: a read-only
customer conversation gets escalate_to_human back, run against no real
ticket, and the response reports the team and note it would have handed
the conversation to. Nothing reaches Trengo - there is no live mode here.

Design notes:

- **Two personas, one agent.** ``customer`` is the same "Alex" that answers
  the phone; ``internal`` swaps in the staff-facing prompt. Both share the
  agent's knowledge, manuals, memory and CRM tools, so there is only ever
  one brain to maintain.
- **Read-only by default off the phone.** Internal chats never write, and a
  staff member previewing the customer experience gets the customer brain
  with the write tools withheld unless the caller explicitly asks for them -
  create_lead reaches the real CRM, so previewing must not be able to
  manufacture leads by accident.
- **Bind to localhost.** Like admin_api.py, the default bind is 127.0.0.1,
  so the CRM backend calls it directly and nothing is publicly exposed. Set
  CHAT_API_BIND=0.0.0.0 only behind a firewall or reverse proxy.
- **Sessions live in memory**, keyed by whatever id the CRM sends (its own
  conversation id). Idle sessions are evicted after CHAT_SESSION_TTL_SECONDS
  and the total is capped by CHAT_MAX_SESSIONS, so a long-running server
  cannot grow without bound. The CRM keeps the durable transcript.
"""

from __future__ import annotations

import hmac
import json
import os
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import anthropic

import agent_config
import agent_context
import model_health
import organisations
from agent import (CHANNEL_EMAIL, CHANNEL_MESSAGING, PERSONA_CUSTOMER, PERSONA_INTERNAL, PERSONAS, CallCenterAgent,
                   local_now, local_time_label)

BIND = os.environ.get("CHAT_API_BIND", "127.0.0.1")
PORT = int(os.environ.get("CHAT_API_PORT", "8082"))
SESSION_TTL = int(os.environ.get("CHAT_SESSION_TTL_SECONDS", str(2 * 60 * 60)))
MAX_SESSIONS = int(os.environ.get("CHAT_MAX_SESSIONS", "200"))
MAX_MESSAGE_CHARS = int(os.environ.get("CHAT_MAX_MESSAGE_CHARS", "8000"))


def _organisation_tag() -> str:
    """'org 2 / ' in log lines for any organisation but the home one."""
    return "" if organisations.is_home() else f"org {organisations.current()} / "


def _log(text: str) -> None:
    print(f"[chat] {text}", file=sys.stderr)


class Session:
    """One conversation: the agent plus its bookkeeping."""

    def __init__(self, session_id: str, persona: str, read_only: bool,
                 actor_grant: str | None = None, agent_slug: str | None = None,
                 handover_rehearsal: bool = False):
        self.id = session_id
        # Built inside the request's organisation (stores, settings, CRM calls).
        self.organisation = organisations.current()
        self.key = (self.organisation, session_id)
        self.persona = persona
        self.read_only = read_only
        self.handover_rehearsal = handover_rehearsal
        # Opaque to us: the CRM issued it, the CRM reads it. Held for the
        # session so every turn is attributed to the same staff member.
        self.actor_grant = actor_grant
        # Config is snapshotted here, for the life of the session.
        self.agent_slug = agent_slug
        self.config = agent_config.fetch_or_none(agent_slug) if agent_config.available() else None
        # A customer conversation here is chat (or an eval replay of WhatsApp),
        # so the messaging rules apply; staff chat gets neither channel's.
        self.agent = CallCenterAgent(persona=persona, read_only=read_only, config=self.config,
                                     handover_rehearsal=handover_rehearsal,
                                     channel=CHANNEL_MESSAGING if persona == PERSONA_CUSTOMER else None)
        self.created = time.time()
        self.last_used = self.created
        self.turns = 0
        self.lock = threading.Lock()


class SessionStore:
    """TTL + size capped session registry, safe across handler threads."""

    def __init__(self):
        # Keyed by (organisation, session id): the CRM's ids repeat between
        # organisations, and a session holds one organisation's actor grant.
        self._sessions: dict[tuple[int, str], Session] = {}
        self._lock = threading.Lock()

    def _evict_locked(self) -> None:
        cutoff = time.time() - SESSION_TTL
        for key in [s.key for s in self._sessions.values() if s.last_used < cutoff]:
            self._sessions.pop(key, None)
            _log(f"session {key[1]} (organisation {key[0]}) expired")
        while len(self._sessions) > MAX_SESSIONS:
            oldest = min(self._sessions.values(), key=lambda s: s.last_used)
            self._sessions.pop(oldest.key, None)
            _log(f"session {oldest.id} (organisation {oldest.organisation}) evicted (cap {MAX_SESSIONS})")

    def get_or_create(self, session_id: str, persona: str, read_only: bool,
                      actor_grant: str | None = None,
                      agent_slug: str | None = None,
                      handover_rehearsal: bool = False) -> tuple[Session, bool]:
        key = (organisations.current(), session_id)
        with self._lock:
            self._evict_locked()
            existing = self._sessions.get(key)
            # A persona or permission change starts a fresh conversation
            # rather than continuing one under different rules.
            # A different agent is a different conversation, like a persona change.
            if existing and (existing.persona != persona
                             or existing.read_only != read_only
                             or existing.agent_slug != agent_slug
                             or existing.handover_rehearsal != handover_rehearsal):
                self._sessions.pop(key, None)
                existing = None
            if existing:
                # Refresh the grant: the CRM reissues it as it nears expiry.
                if actor_grant:
                    existing.actor_grant = actor_grant
                return existing, False
            session = Session(session_id, persona, read_only, actor_grant, agent_slug, handover_rehearsal)
            self._sessions[key] = session
            return session, True

    def drop(self, session_id: str) -> bool:
        """End one of the request's organisation's sessions."""
        with self._lock:
            return self._sessions.pop((organisations.current(), session_id), None) is not None

    def listing(self) -> list[dict]:
        """The request's organisation's live sessions."""
        organisation = organisations.current()
        with self._lock:
            self._evict_locked()
            return [
                {"session_id": s.id, "persona": s.persona, "read_only": s.read_only,
                 "agent": s.agent_slug, "has_actor": bool(s.actor_grant),
                 "turns": s.turns, "idle_seconds": int(time.time() - s.last_used)}
                for s in sorted(self._sessions.values(), key=lambda s: s.last_used, reverse=True)
                if s.organisation == organisation
            ]


STORE = SessionStore()


def opening_context(persona: str, read_only: bool, context: dict,
                    handover_rehearsal: bool = False, config: dict | None = None) -> str:
    """First user turn of a session: channel metadata, injected here rather
    than in the system prompt so the cached prefix stays byte-stable."""
    now = local_now(config)
    when = local_time_label(config)

    if persona == PERSONA_INTERNAL:
        who = str(context.get("user_name") or "a staff member")
        role = str(context.get("user_role") or "")
        lines = [
            f"[Chat metadata - not written by the person] Now ({when}): {now}. "
            f"Channel: CRM internal chat (written, staff-facing). You are talking to {who}"
            + (f", role: {role}" if role else "")
            + ", already authenticated by the CRM.",
            "This conversation is read-only: you have no booking, cancelling, lead-creation "
            "or escalation tools, and memory is view-only. Say so plainly if asked to do one "
            "of those, and hand over the details they would need instead.",
            "Do not greet - wait for their question and answer it directly.",
        ]
        return "\n".join(lines)

    # The eval replays real conversations and names their channel, so the
    # agent knows which line the customer is already writing on.
    channel = " ".join(str(context.get("channel") or "").split())[:120] or "web chat"
    lines = [
        f"[Chat metadata - not written by the caller] Now ({when}): {now}. "
        f"Channel: {channel} (written conversation - reply in the customer's language, "
        "no greeting on every message, keep it brief).",
    ]
    if read_only:
        withheld = "lead-creation tool" if handover_rehearsal else "lead-creation and handover tools"
        lines.append(
            f"Note: this is a preview session with the {withheld} withheld. Handle the "
            "conversation normally, but if it reaches the point of actually creating a lead"
            + ("" if handover_rehearsal else " or handing over")
            + ", explain that this preview cannot complete the action rather than claiming it is done."
        )
    lines.append("Greet the customer now.")
    return "\n".join(lines)


ENGAGE_MAX_MESSAGES = int(os.environ.get("ENGAGE_TURN_MAX_MESSAGES", "40"))
ENGAGE_SPEAKERS = {"customer": "Customer", "team": "Team", "journey": "Us (automated)", "agent": "You (earlier)",
                   "note": "Internal comment from the team (context only - never quote it to the customer)"}
ENGAGE_CRM_LINES = 12
# Draft mode: an advisor asked for a draft in Engage's reply box and sends it
# themselves - the same rules as the Trengo Assist drafts.
ENGAGE_DRAFT_INSTRUCTIONS = (
    "Draft mode: {advisor} from the team reads your reply, may change it, and sends it to the customer under "
    "their own name. Write only the message to the customer, exactly as it should reach them, on behalf of the "
    "team - do not introduce yourself or sign with a name, and never add a note, summary or lead details for the "
    "advisor. The sender is the team, so write as them: \"I'll check\" or \"we'll check\", never \"the team will "
    "check\" or \"a colleague will contact you\" about something the sender can do in this conversation. You "
    "cannot create leads here: when you would, make sure your reply asks for whatever the team still needs; the "
    "advisor creates the lead from the conversation."
)


def engage_turn(payload: dict, agent_factory=CallCenterAgent) -> dict:
    """One turn of the CRM's Engage inbox: a journey's "Assign to AI agent"
    step hands the whole conversation over and sends the answer itself
    (mode "reply"), or an advisor asks for a draft in the reply box and sends
    it themselves (mode "draft": read-only, any last speaker, internal
    comments and the CRM's customer card as context).

    A fresh agent per turn, fed the whole conversation (like the Trengo Assist
    drafts), so nothing depends on a session surviving between the customer's
    messages. Customer persona; handover is rehearsed (escalate_to_human runs
    against no ticket and is reported back): Engage hands the conversation to
    its team itself. Lead creation only when the step allows it.

    payload: {"agent": slug, "channel": "whatsapp"|"email"|..., "channel_name": str,
              "customer": {"name": str, "phone": str},
              "conversation": [{"from": "customer"|"team"|"journey"|"agent"|"note", "text": str}, ...],
              "may_create_leads": bool, "team": str (Engage's team for the conversation),
              "mode": "reply"|"draft", "advisor": str, "crm": [str, ...]}  (the last three: drafts)
    returns: {"reply": str, "handover": null | {"team": str, "note": str}, "tools_used": [...], "agent": slug}
    """
    draft = str(payload.get("mode") or "reply") == "draft"
    conversation = [m for m in (payload.get("conversation") or []) if isinstance(m, dict) and str(m.get("text") or "").strip()]
    if not draft:
        # A journey answers the customer; comments are the team's, not for it.
        conversation = [m for m in conversation if m.get("from") != "note"]
    if not conversation:
        raise ValueError("the conversation is empty")
    if not draft and conversation[-1].get("from") != "customer":
        raise ValueError("the conversation must end with the customer's message")

    slug = str(payload.get("agent") or "").strip() or None
    config = agent_config.fetch_or_none(slug) if agent_config.available() else None
    if not draft and (config or {}).get("drafts_only"):
        # "Drafts only" (Step D5): the agent writes Inbox drafts and never answers a
        # customer itself. The CRM checks first; this holds even if it didn't.
        raise PermissionError("this agent writes drafts only: it can't answer a customer itself")
    channel = CHANNEL_EMAIL if str(payload.get("channel") or "").lower() == "email" else CHANNEL_MESSAGING
    may_create_leads = bool(payload.get("may_create_leads")) and not draft
    agent = agent_factory(persona=PERSONA_CUSTOMER, read_only=not may_create_leads, config=config,
                          handover_rehearsal=True, channel=channel)

    channel_label = " - ".join(filter(None, [str(payload.get("channel") or "").strip(), " ".join(str(payload.get("channel_name") or "").split())[:120]])) or "messaging"
    customer = payload.get("customer") if isinstance(payload.get("customer"), dict) else {}
    advisor = " ".join(str(payload.get("advisor") or "").split())[:80] or "An advisor"
    lines = [
        f"[Conversation metadata - not written by the customer] Now ({local_time_label(config)}): {local_now(config)}. "
        f"Channel: {channel_label} (written conversation - reply in the customer's language, "
        "no greeting on every message, keep it brief). "
        + (ENGAGE_DRAFT_INSTRUCTIONS.format(advisor=advisor) if draft
           else "You are answering on your own: what you write is sent to the customer as it is."),
    ]
    if customer.get("name"):
        lines.append(f"Customer name: {str(customer['name'])[:120]}.")
    if customer.get("phone"):
        lines.append(f"Phone number: {str(customer['phone'])[:40]}.")
    crm = [" ".join(str(line).split())[:200] for line in (payload.get("crm") or []) if str(line).strip()] if draft else []
    if crm:
        lines.append("\nWhat the CRM shows about this customer (from the CRM, not written by the customer):")
        lines.extend(f"- {line}" for line in crm[:ENGAGE_CRM_LINES])
    lines.append("\nConversation so far (oldest first):")
    for message in conversation[-ENGAGE_MAX_MESSAGES:]:
        who = ENGAGE_SPEAKERS.get(str(message.get("from")), "Team")
        lines.append(f"{who}: {str(message['text'])[:MAX_MESSAGE_CHARS]}")
    if not draft:
        lines.append("\nWrite your reply to the customer's latest message(s). If they ask for a person, or you cannot "
                     "help, hand the conversation over (escalate_to_human) and tell them a colleague will reply.")
    else:
        last = next((m for m in reversed(conversation) if m.get("from") != "note"), conversation[-1])
        lines.append("\n" + ("Write the reply to the customer's latest message(s)." if last.get("from") == "customer"
                              else "The team wrote last: write the follow-up the team should send now."))
        lines.append("If a colleague should take this over (the customer asks for a person, or it needs someone you "
                     "can't stand in for), still write the best reply to send now, and call escalate_to_human with "
                     "the reason so the advisor sees it.")

    with agent_context.conversation(
        agent_slug=(config or {}).get("slug"),
        agent_config=config,
        trengo_ticket_id=f"engage-{uuid.uuid4().hex[:10]}",
        trengo_dry_run=True,   # a rehearsal: nothing reaches Trengo, Engage hands over itself
        # Engage's team for the conversation: a handover needs no Trengo team here.
        engage_team=" ".join(str(payload.get("team") or "").split())[:120] or "the team",
    ):
        before = len(getattr(agent, "messages", []))
        reply = agent.send("\n".join(lines))
        tools_used = ChatHandler._tools_used(getattr(agent, "messages", [])[before:])
        handed_to = agent_context.handed_over()
        note = agent_context.handover_note()
        summary = agent_context.handover_summary()

    return {
        "reply": reply or "",
        "handover": {"team": handed_to, "note": note, "summary": summary} if handed_to else None,
        "tools_used": tools_used,
        "agent": (config or {}).get("slug") or slug,
        "mode": "draft" if draft else "reply",
    }


def first_turn(opening: str, persona: str, message: str) -> str:
    """A new session's first turn: its metadata, then the person's message."""
    who = "Their first message" if persona == PERSONA_INTERNAL else "The customer's first message"
    return f"{opening}\n\n{who}:\n{message}"


class _LineWriter:
    """A streamed reply: newline-delimited JSON, flushed line by line, on a
    connection that closes when the turn ends (HTTP/1.0, no length). A reader
    that has gone away only stops the writing, never the turn - the session's
    history must still record it."""

    def __init__(self, handler: BaseHTTPRequestHandler):
        self.wfile = handler.wfile
        self.open = True
        handler.send_response(200)
        handler.send_header("Content-Type", "application/x-ndjson")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("X-Accel-Buffering", "no")
        handler.end_headers()

    def write(self, payload: dict) -> None:
        if not self.open:
            return
        try:
            self.wfile.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.open = False


class ChatServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, token: str):
        super().__init__(address, ChatHandler)
        self.token = token


class ChatHandler(BaseHTTPRequestHandler):
    server: ChatServer

    def log_message(self, *args) -> None:
        pass

    # -- plumbing ---------------------------------------------------------------

    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, indent=2).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        supplied = self.headers.get("X-Chat-Token", "")
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            supplied = auth[len("Bearer "):]
        return bool(self.server.token) and hmac.compare_digest(supplied, self.server.token)

    def _organisation(self) -> int | None:
        """The organisation the CRM named (X-Organisation), or None after
        refusing one this runtime can't serve."""
        try:
            return organisations.from_header(self.headers.get(organisations.HEADER))
        except organisations.OrganisationError as exc:
            self._send_json(exc.status, {"error": str(exc)})
            return None

    def _body(self) -> dict | None:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            self._send_json(400, {"error": "empty body"})
            return None
        if length > MAX_MESSAGE_CHARS * 4:
            self._send_json(413, {"error": "body too large"})
            return None
        try:
            payload = json.loads(self.rfile.read(length))
        except ValueError:
            self._send_json(400, {"error": "body must be JSON"})
            return None
        if not isinstance(payload, dict):
            self._send_json(400, {"error": "body must be a JSON object"})
            return None
        return payload

    # -- HTTP methods ------------------------------------------------------------

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/")
        if path == "/healthz":
            self._send_json(200, {"ok": True, "service": "chat", **model_health.snapshot()})
            return
        if not self._authorized():
            self._send_json(401, {"error": "bad or missing chat token"})
            return
        if path == "/chat/sessions":
            organisation = self._organisation()
            if organisation is None:
                return
            with agent_context.organisation(organisation):
                self._send_json(200, {"sessions": STORE.listing()})
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self):
        if not self._authorized():
            self._send_json(401, {"error": "bad or missing chat token"})
            return
        organisation = self._organisation()
        if organisation is None:
            return
        # Sessions, the agent's settings and stores, and its CRM calls follow it.
        with agent_context.organisation(organisation):
            self._post()

    def _post(self):
        path = self.path.split("?")[0].rstrip("/")
        if path == "/engage/turn":
            self._engage_turn()
            return
        if path != "/chat":
            self._send_json(404, {"error": "not found; POST /chat or /engage/turn"})
            return
        payload = self._body()
        if payload is None:
            return

        message = str(payload.get("message") or "").strip()
        if not message:
            self._send_json(400, {"error": "message is required"})
            return
        if len(message) > MAX_MESSAGE_CHARS:
            self._send_json(413, {"error": f"message exceeds {MAX_MESSAGE_CHARS} characters"})
            return

        persona = str(payload.get("persona") or PERSONA_CUSTOMER)
        if persona not in PERSONAS:
            self._send_json(400, {"error": f"persona must be one of {list(PERSONAS)}"})
            return

        read_only = payload.get("read_only")
        # Internal chats are read-only, full stop; a caller cannot opt out.
        read_only = True if persona == PERSONA_INTERNAL else bool(True if read_only is None else read_only)

        session_id = str(payload.get("session_id") or "").strip() or f"chat-{uuid.uuid4().hex[:12]}"
        context = payload.get("context") if isinstance(payload.get("context"), dict) else {}

        # Only an internal conversation carries an actor: a customer-preview
        # chat must stay customer-scoped in the CRM even for an admin.
        actor_grant = None
        if persona == PERSONA_INTERNAL:
            actor_grant = str(payload.get("actor_grant") or context.get("actor_grant") or "").strip() or None

        agent_slug = str(payload.get("agent") or "").strip() or None
        streaming = bool(payload.get("stream"))

        handover = payload.get("handover")
        if handover not in (None, "", "dry_run"):
            self._send_json(400, {"error": 'handover must be "dry_run" - there is no live handover here'})
            return
        # Rehearsal only makes sense where handover is what a real customer
        # channel would do; it never touches a ticket either way.
        rehearsal = handover == "dry_run" and persona == PERSONA_CUSTOMER and read_only

        session, is_new = STORE.get_or_create(session_id, persona, read_only, actor_grant, agent_slug,
                                              rehearsal)

        # Streamed: one JSON line per update ({"type": "progress", "text",
        # "tool"}), then {"type": "done", ...the usual reply...} or
        # {"type": "error", "status", "error"}. Headers go out now, before the
        # model runs, so the CRM can show the reply as it is written.
        lines = _LineWriter(self) if streaming else None
        on_progress = (lambda text, tool: lines.write({"type": "progress", "text": text, "tool": tool})) if lines else None

        def finish(status: int, body: dict) -> None:
            if lines:
                lines.write({"type": "done" if status == 200 else "error", "status": status, **body})
            else:
                self._send_json(status, body)

        try:
            # One turn at a time per session: the agent mirrors its own
            # history, so concurrent turns would interleave it.
            # The agent's slug rides on the turn so tools that read a store
            # mid-conversation (manual search) use this agent's files.
            with session.lock, agent_context.conversation(
                actor_grant=session.actor_grant,
                agent_slug=(session.config or {}).get("slug"),
                agent_config=session.config,
                trengo_ticket_id=f"rehearsal-{session_id}" if rehearsal else None,
                trengo_dry_run=True,
            ):
                # A new session's metadata travels with its first message, in
                # one turn: answering the metadata on its own first cost a
                # whole extra model call on every first message.
                turn = (first_turn(opening_context(persona, read_only, context, rehearsal,
                                                   getattr(session.agent, "config", None)), persona, message)
                        if is_new else message)
                before = len(session.agent.messages)
                reply = session.agent.send(turn, on_progress=on_progress) if on_progress else session.agent.send(turn)
                tools_used = self._tools_used(session.agent.messages[before:])
                handed_to = agent_context.handed_over()
                handed_over = {"team": handed_to, "note": agent_context.handover_note(),
                               "summary": agent_context.handover_summary()} if handed_to else None
                session.turns += 1
                session.last_used = time.time()
        except anthropic.RateLimitError as exc:
            retry = exc.response.headers.get("retry-after", "60")
            finish(429, {"error": "the model is rate limited", "retry_after": retry})
            return
        except anthropic.APIStatusError as exc:
            finish(502, {"error": f"model API error {exc.status_code}: {exc.message}"})
            return
        except anthropic.APIConnectionError:
            finish(504, {"error": "could not reach the model API"})
            return
        except Exception as exc:  # never leak a traceback to the CRM
            _log(f"session {session_id} failed: {exc.__class__.__name__}: {exc}")
            finish(500, {"error": f"agent error ({exc.__class__.__name__})"})
            return

        _log(f"[{_organisation_tag()}{(session.config or {}).get('slug') or 'built-in'}] {persona} session {session_id} turn {session.turns} "
             f"({len(message)} chars in, {len(reply)} out, tools: {','.join(tools_used) or '-'}"
             f"{', streamed' if streaming else ''})")
        finish(200, {
            "session_id": session_id,
            "agent": (session.config or {}).get("slug") or agent_slug,
            "agent_name": (session.config or {}).get("name"),
            "persona": persona,
            "read_only": read_only,
            "reply": reply,
            "tools_used": tools_used,
            "turns": session.turns,
            "new_session": is_new,
            "handover": handed_over,
        })

    def _engage_turn(self) -> None:
        payload = self._body()
        if payload is None:
            return
        try:
            result = engage_turn(payload)
        except PermissionError as exc:
            self._send_json(403, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except anthropic.RateLimitError as exc:
            self._send_json(429, {"error": "the model is rate limited", "retry_after": exc.response.headers.get("retry-after", "60")})
            return
        except anthropic.APIStatusError as exc:
            self._send_json(502, {"error": f"model API error {exc.status_code}: {exc.message}"})
            return
        except anthropic.APIConnectionError:
            self._send_json(504, {"error": "could not reach the model API"})
            return
        except Exception as exc:  # never leak a traceback to the CRM
            _log(f"engage turn failed: {exc.__class__.__name__}: {exc}")
            self._send_json(500, {"error": f"agent error ({exc.__class__.__name__})"})
            return
        _log(f"[{_organisation_tag()}{result.get('agent') or 'built-in'}] engage {result.get('mode', 'reply')} ({len(result['reply'])} chars out, "
             f"tools: {','.join(result['tools_used']) or '-'}{', handover' if result['handover'] else ''})")
        self._send_json(200, result)

    def do_DELETE(self):
        if not self._authorized():
            self._send_json(401, {"error": "bad or missing chat token"})
            return
        parts = self.path.split("?")[0].strip("/").split("/")
        if len(parts) != 2 or parts[0] != "chat":
            self._send_json(405, {"error": "DELETE /chat/{session_id}"})
            return
        organisation = self._organisation()
        if organisation is None:
            return
        with agent_context.organisation(organisation):
            dropped = STORE.drop(parts[1])
        self._send_json(200 if dropped else 404,
                        {"ended": dropped, "session_id": parts[1]}
                        if dropped else {"error": f"no live session {parts[1]}"})

    @staticmethod
    def _tools_used(new_messages: list[dict]) -> list[str]:
        """Tool names the model called on this turn, in order, deduplicated -
        the CRM shows them so staff can see what the answer rests on."""
        names: list[str] = []
        for message in new_messages:
            content = message.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                name = getattr(block, "name", None)
                if getattr(block, "type", None) in {"tool_use", "server_tool_use"} and name:
                    if name not in names:
                        names.append(name)
        return names


def main() -> None:
    token = os.environ.get("CHAT_API_TOKEN", "").strip()
    if not token:
        print("CHAT_API_TOKEN is not set. Generate one: openssl rand -hex 24", file=sys.stderr)
        raise SystemExit(1)
    if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        print("ANTHROPIC_API_KEY is not set - the agent cannot answer.", file=sys.stderr)
        raise SystemExit(1)
    server = ChatServer((BIND, PORT), token)
    _log(f"chat API listening on {BIND}:{PORT} (token required)")
    server.serve_forever()


if __name__ == "__main__":
    main()
