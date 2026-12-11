"""Which CRM organisation a request is for (the CRM's step O1, "organisations").

The CRM became several organisations, each with its own database and its own
address (crm.anbholding.com is ANB, organisation 1). One runtime serves all of
them, so every request the CRM sends here names its organisation in the
``X-Organisation`` header, and everything the request touches follows it:

- **The CRM it calls back.** The home organisation (``CRM_HOME_ORGANISATION``,
  1) is ``CRM_API_BASE_URL``, as before. Any other is reached at the address the
  CRM lists at ``GET {CRM_API_BASE_URL}/organisations`` - never at an address a
  request supplies, so the CRM token can't be sent anywhere else. An
  organisation the CRM doesn't list is refused.
- **Its files.** Each store (knowledge, manuals, memory, sources, catalogues)
  keeps the home organisation's files where they always were; another
  organisation's live in ``<store>/organisations/<id>/`` with the same layout
  inside (shared files, ``agents/<slug>/``). The home store never shows or
  serves that folder.
- **Agent settings, chat sessions and caches** are keyed by organisation:
  agent slugs and ids repeat between organisations.

A request without the header (the Trengo worker, an older CRM) is for the home
organisation.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import requests

import agent_context

HEADER = "X-Organisation"
DIRNAME = "organisations"

DIRECTORY_TTL = float(os.environ.get("ORGANISATIONS_TTL_SECONDS", "300"))
# An organisation missing from the list is asked about again at most this often.
REFRESH_UNKNOWN_AFTER = 30.0
TIMEOUT = float(os.environ.get("ORGANISATIONS_TIMEOUT", "10"))


class OrganisationError(RuntimeError):
    """A request named an organisation this runtime can't serve."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def home() -> int:
    """The organisation CRM_API_BASE_URL belongs to (ANB)."""
    try:
        return int(os.environ.get("CRM_HOME_ORGANISATION", "1").strip() or "1")
    except ValueError:
        return 1


def current() -> int:
    """The organisation of the request being handled (home outside one)."""
    organisation = agent_context.get_organisation()
    return home() if organisation is None else organisation


def is_home(organisation: int | None = None) -> bool:
    return (current() if organisation is None else organisation) == home()


def store_root(base: Path, organisation: int | None = None) -> Path:
    """A store's directory for an organisation: the store itself for the home
    organisation, ``<store>/organisations/<id>`` for any other."""
    organisation = current() if organisation is None else organisation
    return base if organisation == home() else base / DIRNAME / str(organisation)


# -- the CRM's list of organisations --------------------------------------------

_directory: dict[int, str] = {}
_fetched_at = 0.0
_lock = threading.Lock()


def _home_base_url() -> str:
    return os.environ.get("CRM_API_BASE_URL", "").strip().rstrip("/")


def _fetch_directory() -> dict[int, str]:
    base = _home_base_url()
    if not base:
        raise OrganisationError(503, "CRM_API_BASE_URL is not set, so no organisation but the home one can be served.")
    headers = {"Accept": "application/json"}
    api_key = os.environ.get("CRM_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        response = requests.get(f"{base}/organisations", headers=headers, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise OrganisationError(503, f"The CRM's list of organisations is unreachable ({exc.__class__.__name__}).") from exc
    if not response.ok:
        raise OrganisationError(503, f"The CRM's list of organisations answered HTTP {response.status_code}.")
    try:
        rows = response.json().get("organisations") or []
    except (ValueError, AttributeError) as exc:
        raise OrganisationError(503, "The CRM's list of organisations is not JSON.") from exc

    directory: dict[int, str] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        url = str(row.get("api_base_url") or "").strip().rstrip("/")
        try:
            organisation = int(row.get("id"))
        except (TypeError, ValueError):
            continue
        if url.startswith(("https://", "http://")):
            directory[organisation] = url
    return directory


def crm_base_url(organisation: int | None = None) -> str:
    """Where this organisation's agent API answers. Raises OrganisationError
    for an organisation the CRM doesn't list (or when the list can't be read
    and there is no earlier copy)."""
    global _directory, _fetched_at
    organisation = current() if organisation is None else organisation
    if organisation == home():
        return _home_base_url()

    with _lock:
        age = time.time() - _fetched_at
        if organisation in _directory and age < DIRECTORY_TTL:
            return _directory[organisation]
        if organisation not in _directory and _fetched_at and age < REFRESH_UNKNOWN_AFTER:
            raise OrganisationError(404, f"Organisation {organisation} is not known to the CRM.")
        try:
            _directory = _fetch_directory()
        except OrganisationError:
            if organisation in _directory:
                return _directory[organisation]  # an earlier copy beats refusing the turn
            raise
        _fetched_at = time.time()
        if organisation not in _directory:
            raise OrganisationError(404, f"Organisation {organisation} is not known to the CRM.")
        return _directory[organisation]


def from_header(value: str | None) -> int:
    """The organisation an ``X-Organisation`` header names, checked against the
    CRM's list (home when absent). Raises OrganisationError."""
    cleaned = str(value or "").strip()
    if not cleaned:
        return home()
    if not cleaned.isdigit():
        raise OrganisationError(400, f"{HEADER} must be an organisation number.")
    organisation = int(cleaned)
    if organisation != home():
        crm_base_url(organisation)  # refuses an organisation the CRM doesn't list
    return organisation


def clear_cache() -> None:
    global _directory, _fetched_at
    with _lock:
        _directory = {}
        _fetched_at = 0.0
