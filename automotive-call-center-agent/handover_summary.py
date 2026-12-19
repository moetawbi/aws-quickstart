"""The structured handover summary an agent's CRM config may ask for.

Step D5 (2026-12-19, Valencia's academy agent): when the config carries
``handover_summary`` (a list of ``{key, label, hint}``), the ``reason`` that
``escalate_to_human`` writes must be one line per field, ``Label: value``, so
the colleague who takes over reads the same summary every time. The CRM's
rules tell the agent the lines; this module checks them, puts them in the
config's order and hands them back as fields (``summary``) beside the note.

Agents without it (every ANB agent) write their reason as before.
"""

from __future__ import annotations

import re
import unicodedata

MAX_FIELDS = 12
MAX_VALUE_CHARS = 600


def fields(config: dict | None) -> list[dict]:
    """The summary's fields from the agent config, [] when it asks for none."""
    out = []
    for field in (config or {}).get("handover_summary") or []:
        if not isinstance(field, dict):
            continue
        key = str(field.get("key") or "").strip()
        label = " ".join(str(field.get("label") or "").split())
        if key and label:
            out.append({"key": key, "label": label, "hint": " ".join(str(field.get("hint") or "").split())})
    return out[:MAX_FIELDS]


def template(summary_fields: list[dict]) -> str:
    """The lines to write, for the tool's error message."""
    return "; ".join(f"{field['label']}: {field['hint'] or '...'}" for field in summary_fields)


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.casefold())
    return "".join(ch for ch in text if not unicodedata.combining(ch)).strip()


def parse(reason: str, summary_fields: list[dict]) -> tuple[list[dict], list[str]]:
    """The summary in the config's order, and the labels missing or left empty.

    A line belongs to the field whose label starts it ("Child: Omar, 9";
    bullets, bold markers and either colon are allowed); lines that start no
    field continue the one before. A label written twice keeps the first.
    """
    by_label = {_fold(field["label"]): field for field in summary_fields}
    pattern = re.compile(
        r"^\s*(?:[-*\u2022]\s*)?\**\s*(" + "|".join(re.escape(label) for label in sorted(by_label, key=len, reverse=True))
        + r")\s*\**\s*[:\uff1a]\s*(.*)$",
        re.IGNORECASE,
    ) if by_label else None

    values: dict[str, list[str]] = {}
    current = None
    for line in (reason or "").splitlines():
        match = pattern.match(_fold_line(line)) if pattern else None
        if match:
            key = by_label[_fold(match.group(1))]["key"]
            current = None if key in values else key
            if current:
                values[current] = [_original_tail(line, match)]
        elif current and line.strip():
            values[current].append(line.strip())

    summary, missing = [], []
    for field in summary_fields:
        value = " ".join(" ".join(values.get(field["key"]) or []).split())[:MAX_VALUE_CHARS]
        if value:
            summary.append({"key": field["key"], "label": field["label"], "value": value})
        else:
            missing.append(field["label"])
    return summary, missing


def note_text(summary: list[dict]) -> str:
    """The summary as the note's lines, in the config's order."""
    return "\n".join(f"{item['label']}: {item['value']}" for item in summary)


def _fold_line(line: str) -> str:
    # Fold accents and case for matching only; the value is read from the original.
    return "".join(ch for ch in unicodedata.normalize("NFKD", line.casefold()) if not unicodedata.combining(ch))


def _original_tail(line: str, match: re.Match) -> str:
    """The value as written: what follows the first colon of the original line."""
    for colon in (":", "\uff1a"):
        index = line.find(colon)
        if index != -1:
            return line[index + 1:].strip().strip("*").strip()
    return match.group(2).strip()
