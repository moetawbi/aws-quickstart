"""The knowledge base's approved answers that don't fit in an agent's prompt.

The CRM writes a company's approved answers (its knowledge base) into the
agent's system prompt up to about 20,000 characters. Since 2026-12-19 the rest
travel in the agent's config as ``more_answers`` ([{id, title, text}]) and
the agent searches them with ``search_answers`` - nothing is fetched per
search, and a conversation searches the answers of the config it started
with, like everything else in its prompt.

An agent with ``approved_answers_only`` answers questions about the business
only from those answers: the runtime leaves out its knowledge files, its
website / OneDrive sources and manuals (search_knowledge,
search_service_manuals) and its memory notes.

Search is BM25 over each answer's title (counted twice) and texts, in English
and Arabic: Arabic diacritics, hamza forms, ى / ة, the "ال" article and Arabic
digits are folded, so "الحجز" finds "حجز". The CRM's own one-call AI uses the
same rules (app/Services/Knowledge/AnswerSearch.php): keep the two in step.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import unicodedata

MAX_RESULTS = 4
# Results scoring under this share of the best one are left out.
MIN_SHARE_OF_BEST = 0.3
K1 = 1.5
B = 0.75

# The tools an "approved answers only" agent never gets: they read files,
# websites and manuals, not approved answers. (Its memory goes too.)
STRICT_TOOLS_OFF = frozenset({"search_service_manuals", "search_knowledge"})

_STOP_LIST = (
    "a an and are as at be by can do for from has have how i in is it its me my of on or please "
    "that the this to was we what when where which will with you your hi hello thanks thank".split()
    + ["في", "من", "على", "الى", "عن", "ما", "هل", "او", "ان", "انا", "هذا", "هذه", "مع", "كيف", "لو", "يا", "شكرا", "مرحبا"]
)
_ARTICLES = ("وال", "بال", "كال", "فال", "لل", "ال")
_FOLD = str.maketrans({**{chr(0x0660 + d): str(d) for d in range(10)}, "ى": "ي", "ة": "ه"})
_WORD = re.compile(r"[^\W_]+")


def approved_only(config: dict | None) -> bool:
    return bool((config or {}).get("approved_answers_only"))


def more_answers(config: dict | None) -> list[dict]:
    """The approved answers this agent searches (those that didn't fit in its prompt)."""
    return [a for a in (config or {}).get("more_answers") or []
            if isinstance(a, dict) and str(a.get("text") or "").strip()]


def _words(text: str) -> list[str]:
    text = unicodedata.normalize("NFD", str(text).lower().translate(_FOLD))
    # Accents, Arabic diacritics and hamza forms (أ إ آ ؤ ئ decompose to a letter + a mark), tatweel.
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn" and ch != "\u0640")
    return [word for word in (_without_article(w) for w in _WORD.findall(text)) if word]


def tokens(text: str) -> list[str]:
    return [word for word in _words(text) if word not in _STOPWORDS]


def _without_article(word: str) -> str:
    """"الحجز", "والحجز", "بالحجز", "للحجز" -> "حجز" (only when something is left)."""
    for prefix in _ARTICLES:
        if word.startswith(prefix) and len(word) - len(prefix) >= 2:
            return word[len(prefix):]
    return word


# Folded like the words they are compared with ("على" is "علي" by then).
_STOPWORDS = frozenset(word for stop in _STOP_LIST for word in _words(stop))


class AnswerIndex:
    def __init__(self, answers: list[dict]):
        self.answers = answers
        self._freqs: list[dict[str, int]] = []
        self._lens: list[int] = []
        doc_freq: dict[str, int] = {}
        for answer in answers:
            title = str(answer.get("title") or "")
            freqs: dict[str, int] = {}
            for token in tokens(f"{title} {title} {answer.get('text') or ''}"):
                freqs[token] = freqs.get(token, 0) + 1
            self._freqs.append(freqs)
            self._lens.append(sum(freqs.values()))
            for token in freqs:
                doc_freq[token] = doc_freq.get(token, 0) + 1
        n = max(len(answers), 1)
        self._avg = max(1.0, sum(self._lens) / n) if self._lens else 1.0
        self._n = len(answers)
        self._doc_freq = doc_freq

    def search(self, query: str, k: int = MAX_RESULTS) -> list[tuple[float, dict]]:
        terms = list(dict.fromkeys(tokens(query)))
        if not terms or not self.answers:
            return []
        idf = {t: math.log(1 + (self._n - self._doc_freq.get(t, 0) + 0.5) / (self._doc_freq.get(t, 0) + 0.5))
               for t in terms}
        scored = []
        for i, freqs in enumerate(self._freqs):
            score = 0.0
            for term in terms:
                tf = freqs.get(term, 0)
                if tf:
                    norm = K1 * (1 - B + B * self._lens[i] / self._avg)
                    score += idf[term] * tf * (K1 + 1) / (tf + norm)
            if score > 0:
                scored.append((score, self.answers[i]))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        best = scored[0][0] if scored else 0.0
        return [pair for pair in scored if pair[0] >= best * MIN_SHARE_OF_BEST][:max(1, k)]


# One index per distinct answer list (configs repeat across conversations).
_indexes: dict[str, AnswerIndex] = {}
_lock = threading.Lock()
_MAX_INDEXES = 32


def index_for(config: dict | None) -> AnswerIndex:
    answers = more_answers(config)
    key = hashlib.sha256(json.dumps(answers, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    with _lock:
        index = _indexes.get(key)
        if index is None:
            if len(_indexes) >= _MAX_INDEXES:
                _indexes.clear()
            index = _indexes[key] = AnswerIndex(answers)
        return index


def search(config: dict | None, query: str, k: int = MAX_RESULTS) -> list[dict]:
    return [
        {"title": str(answer.get("title") or ""), "text": str(answer.get("text") or ""), "relevance": round(score, 2)}
        for score, answer in index_for(config).search(query, k)
    ]
