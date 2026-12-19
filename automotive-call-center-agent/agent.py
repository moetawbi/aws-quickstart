"""Automotive call center agent built on the Claude API.

The Anthropic SDK's tool runner drives the agentic loop: Claude decides
which dealership tools to call (customer lookup, scheduling, recalls, ...),
the SDK executes them, and iteration continues until Claude has a final
answer for the caller.

Run interactively:
    export ANTHROPIC_API_KEY=...
    python agent.py

Or run the scripted demo call:
    python agent.py --demo
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import threading
import time
from datetime import datetime
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import anthropic

import agent_config
import agent_stores
import knowledge_answers
import model_health
import organisations
from knowledge import get_knowledge_text
import memory_store
from memory_store import FileMemoryTool, ReadOnlyFileMemoryTool, memory_dir
from prompts import INTERNAL_SYSTEM_PROMPT, SYSTEM_PROMPT
from tools import READ_ONLY_TOOLS, TOOLS, escalate_to_human, search_answers

# One shared memory store: what the agent learns in any conversation
# (phone or Trengo) is available to every later conversation. The home
# organisation's; another organisation's shared notebook is made on first use
# (memory_tool_for).
MEMORY = FileMemoryTool()

# The same directory, viewable but not writable - for internal staff chats.
READ_ONLY_MEMORY = ReadOnlyFileMemoryTool()

# Who the agent is talking to. "customer" is every real channel (phone,
# Trengo); "internal" is a staff member in the CRM chat, which swaps in the
# internal prompt and withholds every write tool.
PERSONA_CUSTOMER = "customer"
PERSONA_INTERNAL = "internal"
PERSONAS = (PERSONA_CUSTOMER, PERSONA_INTERNAL)

MODEL = os.environ.get("CALL_CENTER_MODEL", "claude-opus-5")
# Call centers are latency-sensitive; "medium" balances quality and speed.
# Raise to "high" if answers need more depth, lower to "low" for speed.
EFFORT = os.environ.get("CALL_CENTER_EFFORT", "medium")
MAX_TOKENS = 16000
MAX_PAUSE_RESTARTS = 5
# A later text block that shares this much of an earlier one's words (Dice
# over distinct words) restates it; blocks with fewer distinct words than
# RESTATE_MIN_WORDS are never judged - two short lines can share most words
# and still say different things ("Jal El Dib opens at 8" / "Chtaura opens at 8").
RESTATE_MIN_OVERLAP = 0.7
RESTATE_MIN_WORDS = 12

# How a turn is delivered (see _turn_text). Owned by the runtime rather than
# the CRM persona because it describes this code, and constant so the cached
# system prefix stays byte-stable.
OUTPUT_CONTRACT = (
    "# How your replies are delivered\n\n"
    "Everything you write in a turn - before, between and after tool calls - reaches the person "
    "as ONE message, in order. So never narrate what you are doing (no \"let me check\", "
    "\"one moment\", and no mention of your memory, notes or tools), never write the same thing "
    "twice, and make the message read as one coherent reply."
)

# What a conversation arrives on, for the rules that apply to one kind only:
# "email", "messaging" (WhatsApp, chat, social DMs) or None (phone, staff chat).
CHANNEL_EMAIL = "email"
CHANNEL_MESSAGING = "messaging"

# Where opening hours and "today" are measured (the business's local time).
LOCAL_TIMEZONE = os.environ.get("AGENT_TIMEZONE", "Asia/Beirut")


def local_now(config: dict | None = None) -> str:
    """'Thursday 2026-10-29, 17:40' in the agent's local time (its CRM config's
    `timezone`, else AGENT_TIMEZONE). Stated in every conversation's metadata
    so the agent never derives a weekday itself."""
    try:
        now = datetime.now(ZoneInfo(str((config or {}).get("timezone") or LOCAL_TIMEZONE)))
    except (ZoneInfoNotFoundError, ValueError):
        now = datetime.now()
    return now.strftime("%A %Y-%m-%d, %H:%M")


def local_time_label(config: dict | None = None) -> str:
    """How the metadata names that time: 'Lebanon time', 'UAE time'."""
    label = str((config or {}).get("timezone_label") or "").strip()
    if not label:
        label = "Lebanon" if str((config or {}).get("timezone") or LOCAL_TIMEZONE) == "Asia/Beirut" else "local"
    return f"{label} time"


def channel_kind(channel_type: str | None) -> str:
    """Trengo's channel type -> the kind the channel-specific rules use."""
    return CHANNEL_EMAIL if str(channel_type or "").upper() == "EMAIL" else CHANNEL_MESSAGING


def rules_block(config: dict | None, persona: str, channel: str | None) -> str | None:
    """The CRM's built-in rules that fit this conversation, then the agent's
    own rules for this kind of channel. Constant per (agent, persona,
    channel), so each combination keeps a byte-stable cached prefix."""
    config = config or {}
    applies = [
        rule for rule in config.get("system_rules") or []
        if rule.get("channel") in ("all", channel)
        and (rule.get("audience") == "everyone" or persona == PERSONA_CUSTOMER)
    ]
    parts = []
    if applies:
        parts.append("# Rules every agent follows\n\nThese apply to every reply in this conversation.\n\n"
                     + "\n\n".join(f"## {rule.get('title', '').strip()}\n{rule.get('text', '').strip()}"
                                   for rule in applies))
    own = ((config.get("channel_rules") or {}).get(channel) or []) if channel else []
    if own:
        parts.append(f"# Rules for {channel} conversations\n\n" + "\n".join(f"- {rule.strip()}" for rule in own))
    return "\n\n".join(parts) or None


def build_system_blocks(persona: str = PERSONA_CUSTOMER, config: dict | None = None,
                        channel: str | None = None) -> list[dict]:
    """System prompt plus the optional knowledge base, with the prompt-cache
    breakpoint on the last block so the whole prefix is cached. Each new
    conversation snapshots the current knowledge (get_knowledge_text reloads
    only when the directory changes), so knowledge edits - e.g. uploads via
    the admin API - apply to new conversations without a restart while
    ongoing conversations keep a byte-stable, cacheable prefix.

    Each persona has its own byte-stable prefix, so both cache independently.

    When a CRM agent config is given its system prompt replaces the built-in
    one — that is the whole point of agents being CRM records. Without one the
    module constants still apply, so the phone CLI and an unreachable CRM both
    keep working."""
    prompt = INTERNAL_SYSTEM_PROMPT if persona == PERSONA_INTERNAL else SYSTEM_PROMPT
    blocks = [
        {"type": "text", "text": config["system_prompt"] if config else prompt},
        {"type": "text", "text": OUTPUT_CONTRACT},
    ]
    rules = rules_block(config, persona, channel)
    if rules:
        blocks.append({"type": "text", "text": rules})
    # "Approved answers only": the knowledge files never reach the agent.
    knowledge = None if knowledge_answers.approved_only(config) else get_knowledge_text((config or {}).get("slug"))
    if knowledge:
        blocks.append({"type": "text", "text": knowledge})
    blocks[-1]["cache_control"] = {"type": "ephemeral"}
    return blocks


def _is_memory_tool(tool) -> bool:
    """The memory tool is part of the runtime, not a CRM-granted capability."""
    return isinstance(tool, FileMemoryTool)  # ReadOnlyFileMemoryTool included


def _is_runtime_tool(tool) -> bool:
    """Tools no CRM skill grants: the memory, and the approved answers' search
    (the knowledge base is every agent's, not a skill)."""
    return _is_memory_tool(tool) or getattr(tool, "name", None) == "search_answers"


# One memory tool per (organisation, agent, read-only), so every conversation
# with the same agent shares one lock on that agent's notebook. Agent slugs
# repeat between organisations; agent None = that organisation's shared notebook.
_memory_tools: dict[tuple[int, str | None, bool], FileMemoryTool] = {}
_memory_tools_lock = threading.Lock()


def memory_tool_for(config: dict | None, read_only: bool) -> FileMemoryTool:
    """The notebook an agent reads and writes.

    ``memory_scope: shared`` (the seeded agents, and anything with no config)
    is the original single notebook every channel has always shared.
    ``memory_scope: own`` gives the agent a private notebook under
    ``memory/agents/<slug>/``, so two agents never edit each other's notes
    about the same customer.
    """
    slug = agent_stores.safe_slug((config or {}).get("slug"))
    own = (config or {}).get("memory_scope") == "own" and slug is not None

    if not own and organisations.is_home():
        return READ_ONLY_MEMORY if read_only else MEMORY

    # memory_dir() is the request's organisation's (organisations.store_root).
    key = (organisations.current(), slug if own else None, read_only)
    with _memory_tools_lock:
        tool = _memory_tools.get(key)
        if tool is None:
            root = agent_stores.agent_dir(memory_dir(), slug) if own else memory_dir()
            tool = ReadOnlyFileMemoryTool(root) if read_only else FileMemoryTool(root)
            _memory_tools[key] = tool
        return tool


def agent_for(slug: str | None = None, **kwargs) -> "CallCenterAgent":
    """A CallCenterAgent configured from the CRM, falling back to the built-in
    prompts when the CRM has nothing to say."""
    return CallCenterAgent(config=agent_config.fetch_or_none(slug), **kwargs)


class CallCenterAgent:
    """One phone call: owns the conversation history across turns.

    The Messages API is stateless, so the full history is mirrored locally
    and re-sent each turn. The system prompt sits under a cache breakpoint,
    so on every turn after the first it is served from the prompt cache.
    """

    def __init__(self, client: anthropic.Anthropic | None = None,
                 persona: str = PERSONA_CUSTOMER, read_only: bool | None = None,
                 config: dict | None = None, handover_rehearsal: bool = False,
                 channel: str | None = None):
        """persona picks the brain (customer-facing "Alex" vs the internal
        staff assistant); read_only picks the tool surface. They are separate
        because a staff member previewing the customer experience wants the
        customer brain without the power to book a real appointment or create
        a real CRM lead. read_only defaults to True for internal chats and
        False for real customer channels (phone, Trengo).

        handover_rehearsal gives a read-only customer conversation
        escalate_to_human back, for the eval: the caller must run each turn
        with a dry-run Trengo context, so the handover is recorded but no
        ticket is touched."""
        if persona not in PERSONAS:
            raise ValueError(f"unknown persona {persona!r}; use one of {PERSONAS}")
        if read_only is None:
            read_only = persona == PERSONA_INTERNAL
        self.client = client or anthropic.Anthropic()
        self.persona = persona
        self.read_only = read_only
        # Snapshotted for the life of the conversation, prompt included: an
        # edit in the CRM lands on the next new conversation, never mid-call.
        self.config = config
        self.agent_slug = (config or {}).get("slug")
        self.messages: list[dict] = []
        # Per-conversation snapshot; `channel` ("email", "messaging" or None)
        # picks the rules that apply to this kind of conversation.
        self.system_blocks = build_system_blocks(persona, config, channel)
        self.model = (config or {}).get("model") or MODEL
        self.effort = (config or {}).get("effort") or EFFORT
        # Read-only surface: no booking, cancelling, lead creation or
        # escalation, and memory can be viewed but never edited.
        # "Approved answers only" (the CRM's switch, Step D1): no memory
        # notes, no knowledge files (build_system_blocks), no sources or
        # manuals - the business's questions are answered from approved
        # answers alone.
        strict = knowledge_answers.approved_only(config)
        memory = None if strict else memory_tool_for(config, read_only)
        self.memory = memory
        tools = list(READ_ONLY_TOOLS if read_only else TOOLS)
        if read_only and handover_rehearsal and persona == PERSONA_CUSTOMER:
            tools.append(escalate_to_human)
        if strict:
            tools = [tool for tool in tools if getattr(tool, "name", None) not in knowledge_answers.STRICT_TOOLS_OFF]
        # The approved answers that didn't fit in the prompt.
        if knowledge_answers.more_answers(config):
            tools.append(search_answers)
        self.tools = [*tools, *([memory] if memory else [])]

        # An agent config may narrow the surface further. `tools` absent/null
        # means "not configured" and keeps the full surface; a list - even an
        # empty one - is exact, so an agent with every skill switched off
        # answers from knowledge alone instead of silently getting everything.
        # Unknown names are ignored rather than fatal, so adding a tool in the
        # CRM before it exists here degrades to "not available", not a crash.
        allowed = (config or {}).get("tools")
        if allowed is not None:
            allowed = set(allowed)
            self.tools = [
                tool for tool in self.tools
                if getattr(tool, "name", None) in allowed or _is_runtime_tool(tool)
            ]

    def send(self, user_input: str, on_progress=None) -> str:
        """Run one turn and return the reply. With `on_progress`, the turn is
        streamed: it is called as `on_progress(text_so_far, tool_or_None)`
        while the reply is written (at most every PROGRESS_INTERVAL seconds)
        and when a tool starts, so a chat can show the reply growing. The
        returned reply is the same either way (_turn_text)."""
        if not self.messages:
            user_input = self._with_memory_brief(user_input)
        self.messages.append({"role": "user", "content": user_input})
        turn_start = len(self.messages)
        progress = _Progress(on_progress) if on_progress else None

        # The tool runner exits when no client tool ran; a long server turn
        # can end with stop_reason "pause_turn", so restart it (bounded)
        # with the paused assistant turn already appended to the history.
        last = None
        try:
            last = self._run_turn(progress)
        except anthropic.APIError as exc:
            # /healthz reports it: a refused key must not fail quietly for days.
            model_health.record_model_error(exc)
            raise
        model_health.record_model_ok()

        if last is None:
            return ""
        if last.stop_reason == "refusal":
            details = getattr(last, "stop_details", None)
            explanation = getattr(details, "explanation", None) if details else None
            return explanation or (
                "I'm sorry, I can't help with that request. Is there anything "
                "else I can do for your vehicle today?"
            )
        return _turn_text([m for m in self.messages[turn_start:] if m["role"] == "assistant"])

    def _with_memory_brief(self, user_input):
        """The conversation's first message, with what the agent's memory holds
        in front of it: the persona tells the agent to check its memory at the
        start, and viewing it cost one or two model calls each time (two of a
        Trengo draft's three or four, on 2026-12-09, for an empty notebook)."""
        if not memory_store.BRIEF_ENABLED or self.memory is None or not isinstance(user_input, str):
            return user_input
        try:
            brief = self.memory.brief()
        except Exception as exc:  # a notebook that can't be read never blocks the turn
            print(f"[agent] memory brief failed: {exc.__class__.__name__}", file=sys.stderr)
            return user_input
        return f"{brief}\n\n{user_input}"

    def _run_turn(self, progress):
        """The model calls of one turn; returns the last message (or None)."""
        last = None
        for _ in range(MAX_PAUSE_RESTARTS + 1):
            runner = self.client.beta.messages.tool_runner(
                model=self.model,
                max_tokens=MAX_TOKENS,
                thinking={"type": "adaptive"},
                output_config={"effort": self.effort},
                system=self.system_blocks,
                tools=self.tools,
                messages=self.messages,
                **({"stream": True} if progress else {}),
            )
            for item in runner:
                message = progress.consume(item) if progress else item
                last = message
                # Mirror the history - the runner keeps its own copy and
                # does not expose it. Content blocks (thinking included)
                # are echoed back unchanged on the same model.
                self.messages.append({"role": "assistant", "content": message.content})
                tool_response = runner.generate_tool_call_response()
                if tool_response is not None:
                    self.messages.append(tool_response)
            if last is None or last.stop_reason != "pause_turn":
                break
        else:
            raise RuntimeError("Turn still paused after maximum restarts.")
        return last


PROGRESS_INTERVAL = 0.12


class _Progress:
    """Turns a streamed turn's events into `on_progress(text, tool)` calls:
    the reply text written so far (every text block of the turn, in order)
    and the tool the model just started, throttled to PROGRESS_INTERVAL."""

    def __init__(self, callback):
        self.callback = callback
        self.blocks: list[str] = []
        self.tool: str | None = None
        self.last_sent = 0.0

    def consume(self, stream):
        for event in stream:
            kind = getattr(event, "type", "")
            if kind == "content_block_start":
                block = getattr(event, "content_block", None)
                block_type = getattr(block, "type", "")
                if block_type == "text":
                    self.blocks.append("")
                elif block_type in ("tool_use", "server_tool_use"):
                    self.tool = getattr(block, "name", None)
                    self._emit(force=True)
            elif kind == "content_block_delta" and getattr(getattr(event, "delta", None), "type", "") == "text_delta":
                if not self.blocks:
                    self.blocks.append("")
                self.blocks[-1] += event.delta.text
                self.tool = None
                self._emit()
        self._emit(force=True)
        return stream.get_final_message()

    def text(self) -> str:
        return "\n\n".join(block.strip() for block in self.blocks if block.strip())

    def _emit(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self.last_sent < PROGRESS_INTERVAL:
            return
        self.last_sent = now
        try:
            self.callback(self.text(), self.tool)
        except Exception as exc:  # a reader that went away never breaks the turn
            print(f"[agent] progress callback failed: {exc.__class__.__name__}", file=sys.stderr)


def _turn_text(assistant_messages: list[dict]) -> str:
    """Every text block of the turn, not just the last message's: the model
    often says something next to a tool call ("Nahr El Mot is closed on
    Saturdays") and then refers back to it ("as mentioned") afterwards.

    One exception: after escalate_to_human, the first text the model writes
    (with the call or right after it) is the closing message; anything it
    writes later - typically after saving a memory note - is narration such
    as "The handover is done - a colleague will take it from here", so drop it.
    """
    texts: list[str] = []
    handed_over = False
    for message in assistant_messages:
        blocks = message["content"]
        said = [b.text.strip() for b in blocks if getattr(b, "type", None) == "text" and b.text.strip()]
        for text in said:
            _add_text(texts, text)
        if handed_over and said:
            break
        if any(getattr(b, "type", None) == "tool_use" and getattr(b, "name", None) == "escalate_to_human"
               for b in blocks):
            handed_over = True
            if said:
                break
    return "\n\n".join(texts)


def _add_text(texts: list[str], text: str) -> None:
    """Append a text block unless it repeats one already in the turn - the
    model sometimes writes its answer, calls a tool, then writes it again,
    often reworded. Of two near-copies the fuller one is kept; of an answer
    and its rewording, the later one, written with the tool's result."""
    norm = " ".join(text.split()).lower()
    for i, earlier in enumerate(texts):
        seen = " ".join(earlier.split()).lower()
        if norm in seen:
            return
        if seen in norm or SequenceMatcher(None, norm, seen).ratio() > 0.85:
            if len(norm) > len(seen):
                texts[i] = text
            return
        if _restates(earlier, text):
            texts[i] = text
            return
    texts.append(text)


def _restates(earlier: str, later: str) -> bool:
    """`later` says again, in other words, what `earlier` said."""
    a, b = (set(re.findall(r"\w+", t.lower())) for t in (earlier, later))
    if min(len(a), len(b)) < RESTATE_MIN_WORDS:
        return False
    return 2 * len(a & b) / (len(a) + len(b)) >= RESTATE_MIN_OVERLAP


def _call_context() -> str:
    """Per-call context, injected as the first user turn (not the system
    prompt) so the cached system prefix stays byte-stable across calls."""
    return (
        f"[Call metadata - not spoken by the caller] Now (local time): {local_now()}. "
        "Channel: phone. Greet the caller now."
    )


def run_interactive() -> None:
    agent = CallCenterAgent()
    print("ANB call center - type 'quit' to hang up.\n")
    print(f"Alex: {agent.send(_call_context())}\n")
    while True:
        try:
            user_input = input("Caller: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not user_input:
            continue
        if user_input.lower() in {"quit", "exit", "bye"}:
            break
        try:
            print(f"\nAlex: {agent.send(user_input)}\n")
        except anthropic.RateLimitError as e:
            retry_after = e.response.headers.get("retry-after", "60")
            print(f"[rate limited - retry in {retry_after}s]\n", file=sys.stderr)
        except anthropic.APIStatusError as e:
            print(f"[API error {e.status_code}: {e.message}]\n", file=sys.stderr)
        except anthropic.APIConnectionError:
            print("[network error - check connectivity and try again]\n", file=sys.stderr)


def run_demo() -> None:
    """Scripted call exercising lookup, recalls, scheduling, and booking."""
    agent = CallCenterAgent()
    turns = [
        _call_context(),
        "Hi - quick question first: are you open Saturdays, and do you have a shuttle?",
        "Great. I'd like to get an oil change for my truck. My number is 555-123-0003.",
        "Yes, this is Elena Vasquez.",
        "What do you have early next week, mornings if possible?",
        "The first morning slot works. And yes, please take care of that recall at the same time.",
        "While I have you - what's the lug nut torque on this truck? I rotated the tires myself last week.",
        "One more thing - I'm thinking about trading this truck in for the new Lightning. "
        "Can someone from sales call me about that?",
        "Yes, same number is fine, and you can note I'd want to keep my trade-in value in mind. Go ahead.",
    ]
    for turn in turns:
        print(f"Caller: {turn}\n")
        print(f"Alex: {agent.send(turn)}\n{'-' * 60}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Automotive call center agent (Claude)")
    parser.add_argument("--demo", action="store_true", help="run a scripted demo call")
    args = parser.parse_args()
    if args.demo:
        run_demo()
    else:
        run_interactive()


if __name__ == "__main__":
    main()
