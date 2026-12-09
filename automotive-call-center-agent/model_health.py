"""How this process's own work went lately - reported on /healthz.

Each service on the server (admin_api, chat_api, trengo_webhook) is its own
process with its own copy of ANTHROPIC_API_KEY, read once at start-up from
the .env file systemd loads (EnvironmentFile). From 2026-11-28 to 2026-12-07
the Trengo service kept a revoked key: every Assist draft failed with
"invalid x-api-key" while every /healthz said ok and nobody was told. So each
process now reports, with no token and no secret in it:

- model: its own calls to Claude - the last success, the last failure (its
  kind and Anthropic's short message) and how many failed in a row;
- key_changed: whether the key in the .env file differs from the one this
  process uses (a new key was put there but the service was not restarted);
  None when the file can't be read or has no key;
- work: for the Trengo service, how its drafts went (ok = drafted, replied
  or handed over; error = no draft).

The CRM's System Health check (CallCenterAgentCheck) reads it every minute.
Times are Unix timestamps.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from collections import deque

import anthropic

STARTED_AT = time.time()

_lock = threading.Lock()
_model: dict = {"ok_at": None, "error_at": None, "error_kind": None, "error": None,
                "failures_in_row": 0, "calls": 0, "failures": 0}
_work: dict = {"ok_at": None, "error_at": None, "errors_in_row": 0}
_work_log: deque = deque(maxlen=2000)   # (time, ok) - for the last hour's counts


def env_file() -> str:
    """The .env file systemd loads for these services (override: AGENT_ENV_FILE)."""
    return os.environ.get("AGENT_ENV_FILE") or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


def kind_of(exc: BaseException) -> str:
    """auth | billing | rate_limit | overloaded | server | network | request | other"""
    if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return "auth"
    if isinstance(exc, anthropic.RateLimitError):
        return "rate_limit"
    if isinstance(exc, anthropic.APIConnectionError):   # timeouts included
        return "network"
    if isinstance(exc, anthropic.APIStatusError):
        text = _message(exc).lower()
        if "credit balance" in text or "billing" in text:
            return "billing"
        if exc.status_code == 529 or "overloaded" in text:
            return "overloaded"
        return "server" if exc.status_code >= 500 else "request"
    return "other"


def _message(exc: BaseException) -> str:
    """Anthropic's own short message ("invalid x-api-key"), never a request or a key."""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
    return str(getattr(exc, "message", "") or exc.__class__.__name__)


def record_model_ok() -> None:
    with _lock:
        _model.update(ok_at=time.time(), failures_in_row=0, calls=_model["calls"] + 1)


def record_model_error(exc: BaseException) -> None:
    with _lock:
        _model.update(error_at=time.time(), error_kind=kind_of(exc), error=" ".join(_message(exc).split())[:160],
                      failures_in_row=_model["failures_in_row"] + 1,
                      calls=_model["calls"] + 1, failures=_model["failures"] + 1)


def record_work(ok: bool) -> None:
    now = time.time()
    with _lock:
        _work_log.append((now, ok))
        if ok:
            _work.update(ok_at=now, errors_in_row=0)
        else:
            _work.update(error_at=now, errors_in_row=_work["errors_in_row"] + 1)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def key_changed() -> bool | None:
    """True when the .env file now holds another ANTHROPIC_API_KEY than this process uses."""
    try:
        with open(env_file(), encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return None
    on_disk = None
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if line.startswith("ANTHROPIC_API_KEY="):
            on_disk = line.split("=", 1)[1].strip().strip('"').strip("'")
    if not on_disk:
        return None
    return _digest(on_disk) != _digest(os.environ.get("ANTHROPIC_API_KEY", ""))


def snapshot() -> dict:
    """What /healthz adds to {"ok": true}."""
    now = time.time()
    with _lock:
        out = {"started_at": STARTED_AT, "model": dict(_model)}
        if _work_log or _work["ok_at"] or _work["error_at"]:
            recent = [ok for at, ok in _work_log if at >= now - 3600]
            out["work"] = {**_work, "last_hour": len(recent), "errors_last_hour": recent.count(False)}
    out["key_changed"] = key_changed()
    return out


def reset() -> None:
    """For the offline checks."""
    with _lock:
        _model.update(ok_at=None, error_at=None, error_kind=None, error=None, failures_in_row=0, calls=0, failures=0)
        _work.update(ok_at=None, error_at=None, errors_in_row=0)
        _work_log.clear()
