"""Offline checks for CRM organisations - no network, no model.

    .venv/bin/python organisation_checks.py

One runtime serves every CRM organisation (organisations.py). A request names
its organisation in X-Organisation; these checks cover what keeps two
organisations apart: the CRM address each is called back at (read from the
CRM's own list, never from the request), their store folders, memory
notebooks, knowledge and agent-settings caches, catalogue snapshots (also when
read in the background) and chat sessions, while the home organisation (ANB)
keeps every path it had. The CRM is faked at the HTTP layer.
PASS/FAIL per check; exit code 0 = all passed.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

BASE = Path(tempfile.mkdtemp())
for name in ("KNOWLEDGE", "MEMORY", "MANUALS", "SOURCES", "CATALOGUES"):
    (BASE / name.lower()).mkdir()
    os.environ[f"{name}_DIR"] = str(BASE / name.lower())
os.environ["CRM_API_BASE_URL"] = "https://crm.test/api/agent"
os.environ["CRM_API_KEY"] = "test-key"
os.environ.setdefault("ANTHROPIC_API_KEY", "test-not-used")
os.environ.pop("CRM_HOME_ORGANISATION", None)

import requests  # noqa: E402

calls: list[str] = []


class FakeResponse:
    def __init__(self, payload: dict, status: int = 200):
        self.payload, self.status_code, self.ok = payload, status, status < 400

    def json(self):
        return self.payload


def fake_get(url, headers=None, timeout=None, **kwargs):
    calls.append(url)
    if url == "https://crm.test/api/agent/organisations":
        return FakeResponse({"organisations": [
            {"id": 1, "api_base_url": "https://crm.test/api/agent"},
            {"id": 2, "api_base_url": "https://valencia.test/api/agent"},
            {"id": 9, "api_base_url": "ftp://nowhere.test"},  # not http(s): ignored
        ]})
    if url.endswith("/config/front-desk"):
        host = url.split("/")[2]
        return FakeResponse({"slug": "front-desk", "system_prompt": f"You answer for {host}.", "memory_scope": "shared"})
    return FakeResponse({"error": "not found"}, 404)


requests.get = fake_get

import admin_api  # noqa: E402
import agent  # noqa: E402
import agent_config  # noqa: E402
import agent_context  # noqa: E402
import catalogue  # noqa: E402
import chat_api  # noqa: E402
import knowledge  # noqa: E402
import organisations  # noqa: E402
import retrieval  # noqa: E402
import tools  # noqa: E402
from crm import RestCRM  # noqa: E402

failures: list[str] = []


def check(label: str, ok) -> None:
    print(("PASS " if ok else "FAIL ") + label)
    if not ok:
        failures.append(label)


def refused(value) -> int | None:
    try:
        organisations.from_header(value)
    except organisations.OrganisationError as exc:
        return exc.status
    return None


in_valencia = lambda: agent_context.organisation(2)  # noqa: E731

# -- which organisation, and where its CRM answers ------------------------------------------
check("no header, or the home number, is the home organisation without asking the CRM",
      organisations.from_header(None) == 1 and organisations.from_header("1") == 1 and calls == [])
check("another organisation is checked against the CRM's list",
      organisations.from_header("2") == 2 and calls == ["https://crm.test/api/agent/organisations"])
check("an organisation the CRM doesn't list is refused (404), a non-number too (400)",
      refused("3") == 404 and refused("9") == 404 and refused("two") == 400 and refused("2; DROP") == 400)
check("an unknown number doesn't make the runtime ask the CRM again at once",
      refused("3") == 404 and len(calls) == 1)
check("the home organisation is called at CRM_API_BASE_URL, another at the CRM's address for it",
      organisations.crm_base_url(1) == "https://crm.test/api/agent"
      and organisations.crm_base_url(2) == "https://valencia.test/api/agent")

home_client = tools.CRM.client()
with in_valencia():
    valencia_client = tools.CRM.client()
with agent_context.organisation(3):
    unknown = tools.CRM.find_customer_by_phone("+96170000000")
check("the tools call each organisation's own CRM",
      isinstance(home_client, RestCRM) and home_client.base_url == "https://crm.test/api/agent"
      and isinstance(valencia_client, RestCRM) and valencia_client.base_url == "https://valencia.test/api/agent")
check("a tool call for an organisation the CRM doesn't list answers an error, not another CRM's data",
      "not known to the CRM" in unknown.get("error", ""))

# -- stores ----------------------------------------------------------------------------------
with in_valencia():
    valencia_dirs = [knowledge.knowledge_dir(), agent.memory_dir(), retrieval.manuals_dir(),
                     retrieval.sources_dir(), catalogue.catalogues_dir()]
check("the home organisation keeps its store folders",
      knowledge.knowledge_dir() == BASE / "knowledge" and catalogue.catalogues_dir() == BASE / "catalogues")
check("another organisation's stores live in <store>/organisations/<id>",
      valencia_dirs == [BASE / s / "organisations" / "2" for s in ("knowledge", "memory", "manuals", "sources", "catalogues")])

(BASE / "knowledge" / "hours.md").write_text("ANB opens at 8.", encoding="utf-8")
(BASE / "knowledge" / "organisations" / "2").mkdir(parents=True)
(BASE / "knowledge" / "organisations" / "2" / "hours.md").write_text("Valencia opens at 9.", encoding="utf-8")
home_text = knowledge.get_knowledge_text()
with in_valencia():
    valencia_text = knowledge.get_knowledge_text()
check("each organisation's agents read only its knowledge",
      "ANB opens at 8." in home_text and "Valencia" not in home_text
      and "Valencia opens at 9." in valencia_text and "ANB" not in valencia_text)

shared_store = {"dir": BASE / "knowledge", "shared": True, "extensions": {".md"}, "note": ""}
listed = [f["name"] for f in admin_api.AdminHandler._list_store("knowledge", shared_store)["files"]]
check("the home store's listing leaves out other organisations' files",
      listed == ["hours.md"])
check("and a shared upload can't reach their folder",
      admin_api.resolve_in_store(shared_store, "organisations/2/hours.md") is None
      and admin_api.resolve_in_store(shared_store, "organisations") is None)

# -- memory ----------------------------------------------------------------------------------
home_memory = agent.memory_tool_for(None, read_only=False)
with in_valencia():
    valencia_memory = agent.memory_tool_for(None, read_only=False)
    valencia_again = agent.memory_tool_for({"slug": "x", "memory_scope": "shared"}, read_only=False)
    valencia_own = agent.memory_tool_for({"slug": "front-desk", "memory_scope": "own"}, read_only=True)
check("the home organisation's shared notebook is still the one made at start-up",
      home_memory is agent.MEMORY)
check("another organisation gets its own shared notebook, once",
      valencia_memory is valencia_again and valencia_memory.root == (BASE / "memory" / "organisations" / "2").resolve()
      and valencia_memory.shared)
check("and its agents' own notebooks live inside it",
      valencia_own.root == (BASE / "memory" / "organisations" / "2" / "agents" / "front-desk").resolve())


def command(**kwargs):
    return SimpleNamespace(view_range=None, **kwargs)


valencia_memory.create(command(path="/memories/parents.md", file_text="Call after 4 pm."))
check("the home notebook neither shows nor opens another organisation's notes",
      "Call after 4 pm." not in home_memory.brief()
      and "organisations" not in home_memory.view(command(path="/memories"))
      and home_memory.view(command(path="/memories/organisations/2/parents.md")).startswith("Error")
      and home_memory.create(command(path="/memories/organisations/2/x.md", file_text="x")).startswith("Error"))
check("nor counts them towards its own limits", home_memory._usage() == (0, 0))

# -- agent settings --------------------------------------------------------------------------
home_config = agent_config.fetch("front-desk")
with in_valencia():
    valencia_config = agent_config.fetch("front-desk")
check("the same slug in two organisations is two agents, each from its own CRM",
      home_config["system_prompt"] == "You answer for crm.test."
      and valencia_config["system_prompt"] == "You answer for valencia.test.")

# -- catalogues ------------------------------------------------------------------------------
seen: list[Path] = []
real_sync = catalogue.sync
catalogue.sync = lambda config: seen.append(catalogue.catalogues_dir())
with in_valencia():
    started = catalogue.sync_in_background({"id": 7, "source_type": "woocommerce"})
for _ in range(50):
    if seen:
        break
    time.sleep(0.02)
catalogue.sync = real_sync
check("a background catalogue read writes into the organisation that started it",
      started and seen == [BASE / "catalogues" / "organisations" / "2"])
with in_valencia():
    valencia_snapshot = catalogue._snapshot_path(7)
check("catalogue ids repeat between organisations without sharing a snapshot",
      catalogue._snapshot_path(7) == BASE / "catalogues" / "catalogue-7.json"
      and valencia_snapshot == BASE / "catalogues" / "organisations" / "2" / "catalogue-7.json")

# -- chat sessions ---------------------------------------------------------------------------


class FakeAgent:
    def __init__(self, persona=None, read_only=True, config=None, **kwargs):
        self.config, self.messages = config, []


chat_api.CallCenterAgent = FakeAgent
home_session, _ = chat_api.STORE.get_or_create("crm-5-abc", "internal", True, "grant-anb", "front-desk")
with in_valencia():
    valencia_session, is_new = chat_api.STORE.get_or_create("crm-5-abc", "internal", True, "grant-valencia", "front-desk")
    valencia_listing = chat_api.STORE.listing()
check("the same session id in two organisations is two sessions, each with its own grant and agent",
      is_new and valencia_session is not home_session and home_session.actor_grant == "grant-anb"
      and valencia_session.config["system_prompt"] == "You answer for valencia.test.")
home_dropped = chat_api.STORE.drop("crm-5-abc")
with in_valencia():
    valencia_left = [s["session_id"] for s in chat_api.STORE.listing()]
check("an organisation lists and ends only its own sessions",
      len(valencia_listing) == 1 and home_dropped and valencia_left == ["crm-5-abc"]
      and chat_api.STORE.listing() == [])

# -- over HTTP: the admin and chat APIs honour X-Organisation --------------------------------
import threading  # noqa: E402
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402


def serve(server) -> str:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}"


def call(method: str, url: str, token: str, organisation: str | None = None, body: bytes | None = None):
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if organisation is not None:
        headers["X-Organisation"] = organisation
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


admin_url = serve(admin_api.AdminServer(("127.0.0.1", 0), "admin-token"))
put_status, _ = call("PUT", f"{admin_url}/admin/manuals/term-dates.md", "admin-token", "2", b"Term starts 9 January.")
_, home_list = call("GET", f"{admin_url}/admin/manuals", "admin-token")
_, valencia_list = call("GET", f"{admin_url}/admin/manuals", "admin-token", "2")
unknown_status, _ = call("GET", f"{admin_url}/admin/manuals", "admin-token", "3")
check("an upload for an organisation lands in its folder and only its listing shows it",
      put_status == 200 and (BASE / "manuals" / "organisations" / "2" / "term-dates.md").is_file()
      and b"term-dates.md" not in home_list and b"term-dates.md" in valencia_list)
check("the admin API refuses an organisation the CRM doesn't list", unknown_status == 404)

chat_url = serve(chat_api.ChatServer(("127.0.0.1", 0), "chat-token"))
chat_status, chat_body = call("POST", f"{chat_url}/chat", "chat-token", "3", b'{"message": "hello"}')
check("the chat API refuses one before any agent is built",
      chat_status == 404 and b"not known to the CRM" in chat_body)

print(f"\n{'ALL PASSED' if not failures else f'{len(failures)} FAILED'}")
sys.exit(1 if failures else 0)
