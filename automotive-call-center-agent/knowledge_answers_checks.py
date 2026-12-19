"""Offline checks for the approved answers (Step D1 round 2) - no network, no model.

    .venv/bin/python knowledge_answers_checks.py

The CRM writes an agent's approved answers into its prompt up to about 20,000
characters and sends the rest as ``more_answers``; ``approved_answers_only``
makes the agent answer the business's questions from those answers alone.
Checks: the search (English and Arabic, with its folding), search_answers
(given only when there are more answers, whatever the agent's skills), and
the strict mode (no knowledge files, no manuals or sources search, no memory
or memory brief). PASS/FAIL per check; exit code 0 = all passed.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

KNOWLEDGE = Path(tempfile.mkdtemp())
(KNOWLEDGE / "academy.md").write_text("# Academy notes\nThe winter camp is in January.", encoding="utf-8")
os.environ["KNOWLEDGE_DIR"] = str(KNOWLEDGE)
os.environ["MEMORY_DIR"] = tempfile.mkdtemp()
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-test")
os.environ.pop("CRM_API_BASE_URL", None)

import agent  # noqa: E402
import agent_context  # noqa: E402
import knowledge_answers  # noqa: E402
import tools  # noqa: E402

failures: list[str] = []


def check(label: str, ok) -> None:
    print(("PASS " if ok else "FAIL ") + label)
    if not ok:
        failures.append(label)


MORE = [
    {"id": 1, "title": "Trial session", "text": "A first trial session is free for children aged 5 to 14. Book it on WhatsApp."},
    {"id": 2, "title": "What to bring", "text": "Football boots, shin pads and a water bottle.\n\nIn Arabic: حذاء كرة القدم وواقيات الساق وزجاجة ماء."},
    {"id": 3, "title": "حجز الملعب", "text": "يمكن حجز الملعب للحفلات أيام السبت."},
    {"id": 4, "title": "Holidays", "text": "The academy is closed on public holidays."},
]

# -- folding ----------------------------------------------------------------------------------
check("Arabic: diacritics, hamza forms, the article and ة / ى fold",
      knowledge_answers.tokens("بالْحَجْزِ") == ["حجز"]
      and knowledge_answers.tokens("أسئلة") == knowledge_answers.tokens("اسئله")
      and knowledge_answers.tokens("على مستوى") == ["مستوي"])
check("Arabic digits read as digits, accents fold, stopwords go",
      knowledge_answers.tokens("٥ Café, the trial") == ["5", "cafe", "trial"])

# -- search -----------------------------------------------------------------------------------
config = {"slug": "valencia", "more_answers": MORE}
found = knowledge_answers.search(config, "Is the trial free for my son?")
check("an English question finds its answer first", found and found[0]["title"] == "Trial session")
found = knowledge_answers.search(config, "أريد حجز ملعب")
check("an Arabic question finds the Arabic answer (article folded)", found and found[0]["title"] == "حجز الملعب")
found = knowledge_answers.search(config, "ماذا أحضر؟ زجاجة ماء")
check("an Arabic question finds an answer's Arabic text", found and found[0]["title"] == "What to bring")
check("nothing that matches returns nothing", knowledge_answers.search(config, "spaceship") == [])

with agent_context.conversation(agent_config=config):
    result = json.loads(tools.search_answers("what should my child bring"))
check("search_answers returns approved answers with titles and texts",
      result["results"] and result["results"][0]["title"] == "What to bring" and "shin pads" in result["results"][0]["text"])
with agent_context.conversation(agent_config=config):
    result = json.loads(tools.search_answers("spaceship"))
check("search_answers says not to guess when nothing matches", result["results"] == [] and "general knowledge" in result["note"])
with agent_context.conversation(agent_config={"slug": "x"}):
    result = json.loads(tools.search_answers("trial"))
check("search_answers without more answers says so", result["results"] == [] and "no more approved answers" in result["note"])


# -- the agent ----------------------------------------------------------------------------------
def names(a) -> set[str]:
    return {getattr(t, "name", type(t).__name__) for t in a.tools}


def system_text(a) -> str:
    return "\n".join(block["text"] for block in a.system_blocks)


base = {"slug": "valencia", "system_prompt": "You are Valencia's assistant.", "tools": None}
plain = agent.CallCenterAgent(config=base)
check("no more answers: no search_answers", "search_answers" not in names(plain))
check("an ordinary agent keeps its files, sources, manuals and memory",
      "The winter camp is in January." in system_text(plain)
      and {"search_knowledge", "search_service_manuals"} <= names(plain) and plain.memory is not None)

skills = agent.CallCenterAgent(config={**base, "tools": ["search_catalogue"], "more_answers": MORE})
check("search_answers is given with more answers, whatever the skills",
      "search_answers" in names(skills) and "search_catalogue" in names(skills) and "search_knowledge" not in names(skills))

strict = agent.CallCenterAgent(config={**base, "approved_answers_only": True, "more_answers": MORE})
check("approved answers only: the knowledge files are left out", "winter camp" not in system_text(strict))
check("approved answers only: no manuals, no sources search, no memory",
      not ({"search_knowledge", "search_service_manuals"} & names(strict))
      and strict.memory is None and not any(agent._is_memory_tool(t) for t in strict.tools))
check("approved answers only: search_answers and the customer tools stay",
      {"search_answers", "lookup_customer", "search_catalogue", "escalate_to_human"} <= names(strict))
check("approved answers only: no memory brief on the first message",
      strict._with_memory_brief("Hello") == "Hello" and plain._with_memory_brief("Hello") != "Hello")

internal = agent.CallCenterAgent(config={**base, "approved_answers_only": True}, persona=agent.PERSONA_INTERNAL)
check("approved answers only holds for a staff chat too",
      internal.memory is None and "search_knowledge" not in names(internal) and "winter camp" not in system_text(internal))

if failures:
    print(f"\n{len(failures)} check(s) failed", file=sys.stderr)
    sys.exit(1)
print("\nAll checks passed")
