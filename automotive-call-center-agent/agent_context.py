"""Per-conversation context for tool calls.

Tools are plain module-level functions handed to the tool runner, so they
cannot see which conversation they are serving. This holds the bits they need
for the current turn in a ContextVar, set by whichever channel is driving:

- ``actor_grant`` - an opaque, CRM-issued grant naming the staff member behind
  an internal chat. The CRM encrypts it with its own key; the agent never
  reads it, only echoes it back so the CRM can apply that user's permissions.
  Unset on a phone call or a customer chat, which is what makes those
  conversations customer-scoped.
- ``customer_id`` - the caller the agent has already identified, so
  account-scoped tools do not have to ask the model to repeat it.
- ``agent_slug`` - which configured agent is answering, so stores resolve to
  that agent's own knowledge, manuals and memory rather than the shared set.
- ``organisation`` - which CRM organisation the request is for (organisations.py).
  Set for the whole request by the chat and admin APIs, around everything
  else here; unset means the home organisation.

The chat API sets these per turn; agent.py and trengo_worker.py leave them
unset, so every real customer channel stays customer-scoped by default.
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager

_actor_grant: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "actor_grant", default=None
)
_customer_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "customer_id", default=None
)
_agent_slug: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "agent_slug", default=None
)
_agent_config: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "agent_config", default=None
)
_organisation: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "organisation", default=None
)
# {"ticket_id": str, "dry_run": bool, "handed_over": str | None, "note": str}
# - a mutable dict, so a tool can record the handover for the worker (or the
# chat API's rehearsal) to read after the turn.
_trengo: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "trengo", default=None
)


def get_actor_grant() -> str | None:
    return _actor_grant.get()


def get_organisation() -> int | None:
    """The CRM organisation of this request, or None for the home one."""
    return _organisation.get()


@contextmanager
def organisation(organisation_id: int | None):
    """Scope one request to an organisation: stores, agent settings, sessions
    and CRM calls follow it (organisations.py). Always resets."""
    token = _organisation.set(organisation_id)
    try:
        yield
    finally:
        _organisation.reset(token)


def get_customer_id() -> str | None:
    return _customer_id.get()


def get_agent_slug() -> str | None:
    """The agent answering this turn, or None for the shared/built-in stores."""
    return _agent_slug.get()


def get_agent_config() -> dict | None:
    """The config snapshotted when this conversation began - what tools read
    so a mid-call CRM edit never changes the conversation under them."""
    return _agent_config.get()


def get_trengo_ticket_id() -> str | None:
    """The Trengo ticket this turn answers, or None outside a Trengo conversation."""
    ticket = _trengo.get()
    return ticket["ticket_id"] if ticket else None


def trengo_dry_run() -> bool:
    """True when tools must not touch Trengo: the worker's --dry-run, and the
    chat API's handover rehearsal (which has no real ticket at all)."""
    ticket = _trengo.get()
    return bool(ticket and ticket.get("dry_run"))


def engage_team() -> str | None:
    """In an Engage conversation (POST /engage/turn): the team Engage gives
    the conversation to when the agent hands over. Engage moves it itself, so
    a handover needs no Trengo team. None outside Engage."""
    ticket = _trengo.get()
    return (ticket or {}).get("engage_team") or None


def mark_handed_over(team: str, note: str = "", summary: list | None = None) -> None:
    """Called by escalate_to_human once the ticket is re-assigned. ``summary``
    is the structured handover summary, when the agent's config asks for one."""
    ticket = _trengo.get()
    if ticket is not None:
        ticket["handed_over"] = team
        ticket["note"] = note
        ticket["summary"] = list(summary or [])


def handed_over() -> str | None:
    """The team this turn handed the ticket to, if it did."""
    ticket = _trengo.get()
    return ticket.get("handed_over") if ticket else None


def handover_note() -> str:
    """The note the handover left for the team ("" when there was none)."""
    ticket = _trengo.get()
    return (ticket or {}).get("note") or ""


def handover_summary() -> list[dict]:
    """The handover's structured summary, [{key, label, value}] ([] when none)."""
    ticket = _trengo.get()
    return list((ticket or {}).get("summary") or [])


def set_customer_id(customer_id: str | None) -> None:
    """Remembered when a lookup identifies the caller, so later tools can
    default to them."""
    _customer_id.set(customer_id or None)


@contextmanager
def conversation(actor_grant: str | None = None, customer_id: str | None = None,
                 agent_slug: str | None = None, agent_config: dict | None = None,
                 trengo_ticket_id: str | None = None, trengo_dry_run: bool = False,
                 engage_team: str | None = None):
    """Scope one turn's context; always resets, so a failed turn cannot leak
    an actor - or the wrong agent's stores - into the next conversation
    handled by this thread."""
    grant_token = _actor_grant.set(actor_grant or None)
    customer_token = _customer_id.set(customer_id or None)
    agent_token = _agent_slug.set(agent_slug or None)
    config_token = _agent_config.set(agent_config or None)
    trengo_token = _trengo.set(
        {"ticket_id": str(trengo_ticket_id), "dry_run": trengo_dry_run, "handed_over": None, "note": "",
         "engage_team": (engage_team or "").strip() or None}
        if trengo_ticket_id else None
    )
    try:
        yield
    finally:
        _actor_grant.reset(grant_token)
        _customer_id.reset(customer_token)
        _agent_slug.reset(agent_token)
        _agent_config.reset(config_token)
        _trengo.reset(trengo_token)


def headers() -> dict[str, str]:
    """Headers the CRM client adds to every request for this turn."""
    grant = get_actor_grant()
    return {"X-Agent-Actor": grant} if grant else {}
