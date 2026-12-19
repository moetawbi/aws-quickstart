# CRM Integration Spec — anb-used-vehicles

This document is the handoff spec for integrating the **automotive call
center agent** (this repo, branch `claude/automotive-call-center-agent-catotx`)
with the in-house **anb-used-vehicles** CRM. It is written to be executed
by a developer or a Claude Code session running inside the CRM codebase.

The integration has two independent halves, and **neither requires any
change to the agent's code**:

| Half | Direction | CRM builds | Agent side |
|---|---|---|---|
| A. Agent-facing API | agent → CRM | 4 small endpoints | already built (`crm.py` RestCRM) |
| B. Admin module | CRM → agent | 3 admin pages | already built (`admin_api.py`) |

---

## Part A — Agent-facing endpoints (customers + leads)

The agent identifies callers, fetches their vehicles, and creates sales
leads through a tiny REST surface. Implement these 4 endpoints in the CRM
(any base path is fine; it goes in the agent's `CRM_API_BASE_URL`, e.g.
`https://crm.example.com/api/agent`):

### Auth (all endpoints)

`Authorization: Bearer <token>` — one long random API token, stored in CRM
config and in the agent's `CRM_API_KEY`. Requests without a valid token
must get **401/403** (these endpoints expose customer PII). HTTPS in
production.

### A1. `GET {base}/customers?phone={digits}`

Search customers by phone. The agent sends the **last 10 digits only**
(no `+`, spaces, or dashes) — match loosely against stored formats.

Response `200` — either a bare JSON array or wrapped under `customers`,
`data`, `results`, or `items` (the agent unwraps all of these; empty array
= no match):

```json
{"data": [{
  "customer_id": "C-1003",
  "name": "Elena Vasquez",
  "phone": "+96170123456",
  "email": "elena@example.com",
  "vehicles": ["1FTFW1ET5DFC10312"]
}]}
```

Required fields: `customer_id` (string or int), `name`.
Recommended: `phone`, `email`, `vehicles` (**list of VIN strings** — the
agent uses them with its vehicle/service tools). Extra fields are fine and
visible to the agent, so include only what a service advisor may see.

### A2. `GET {base}/customers/{customer_id}`

One customer, same record shape. `404` if unknown.

### A3. `POST {base}/leads`

The agent posts this exact JSON body (all fields strings; `email`,
`customer_id`, `notes` may be empty):

```json
{
  "name": "Elena Vasquez",
  "phone": "+96170123456",
  "lead_type": "trade_in",
  "interest": "Trade 2022 F-150 Lariat for F-150 Lightning",
  "email": "",
  "customer_id": "C-1003",
  "notes": "Wants trade-in value discussed on the call",
  "source": "call_center"
}
```

`lead_type` is one of: `new_vehicle`, `used_vehicle`, `trade_in`,
`test_drive`, `service_contract`, `other`. Map these onto the CRM's lead
pipeline however fits (type column, tags, pipeline stage). `source` is
always `call_center` — route these to the right sales queue.

Response `200/201`: the created record **including a `lead_id`** (or `id`)
field. The agent reads the lead reference back to the customer.

### A4. `GET {base}/leads/{lead_id}`

One lead with at least `lead_id` and `status`. `404` if unknown.

### A5–A7. Vehicles (2026-10-29)

These replaced the demo data in `data_store.py` for `get_vehicle`,
`get_service_history` and `check_recalls`. `MockCRM` still answers them from
`data_store.py` when `CRM_API_BASE_URL` is unset. The CRM answers from its
own records only - never from IMAD's data.

| Endpoint | Tool | Who |
|---|---|---|
| `GET {base}/vehicles/{vin}?customer_id=` | `get_vehicle` | customer (own vehicles only) and staff - make/model/year, Ford Protect cover |
| `GET {base}/vehicles/{vin}/service-history` | `get_service_history` | staff only (403 for a customer) |
| `GET {base}/vehicles/{vin}/recalls` | `check_recalls` | staff only (403 for a customer) - the CRM's Recalls module |

"Staff" is a conversation carrying an actor grant whose CRM user has
`view service cases`.

### A8. `GET {base}/deployments` (Phase 3)

Which agent works which Trengo inbox, and how:
`{"data": [{"channel_id": "1333697", "channel_name": "...", "channel_type": "WA_BUSINESS", "agent": "call-center", "mode": "assist", "work_when": "owned", "delivery": "sidebar"}]}`.
`mode` is `assist` (draft the reply for an advisor) or `autopilot` (answer the
customer); the CRM already reports `assist` unless its server allows
AutoPilot. `delivery` is where an Assist draft goes: `note` (an internal note
on the ticket) or `sidebar` (A9 - shown in the CRM's Trengo sidebar app). `deployments.py` caches it for a minute;
`trengo_worker.py` leaves any inbox not listed - and every inbox while the CRM
is unreachable - to the team, and runs AutoPilot as Assist unless
`TRENGO_REPLIES_ENABLED=1`. The CRM rings `trengo_webhook.py` (bound to
127.0.0.1) with `{"ticket_id"}` for deployed inboxes; see DEPLOYMENT.md.

### A9. `POST {base}/drafts` (sidebar delivery)

For an inbox whose deployment says `delivery: sidebar`, the worker sends its
Assist draft here instead of posting a note:
`{"draft_id", "ticket_id", "channel_id", "agent", "draft", "customer_message",
"handover_team", "handover_reason", "on_request"}` -> `201` (`200` for a
`draft_id` already recorded, so a retry is harmless). The CRM records it with
the note drafts, scores the advisor's reply against it and shows it in
Trengo's sidebar app, where each new draft replaces the last - so a sidebar
draft answers everything the customer wrote since the team last replied. Any
failure and the worker posts the draft as a note instead.

### A10. `GET {base}/config/{agent}` - catalogues and local time

Besides the prompt, tools and rules, an agent's config carries:

- `timezone` / `timezone_label` (`Asia/Beirut` / "Lebanon", `Asia/Dubai` /
  "UAE"): every conversation's metadata states "Now (UAE time): Thursday ..."
  in it (`agent.local_now(config)`), and the local-time system rule names it.
- `platform`: `trengo` (deployed to Trengo inboxes) or `engage` (works inside
  the CRM's Engage: journeys call `POST /engage/turn`).
- `catalogues`: each `{id, name, refresh_minutes, source_type, ...}` with
  either `feed_url` (+ `item_element`) for `xml_feed`, or `store_url` for
  `woocommerce` - a store connected in Engage, read through its public Store
  API (`/wp-json/wc/store/v1/products`), so no key ever reaches the runtime.
  A store is read in the background (`catalogue.sync_in_background`, lock file
  per catalogue); `POST /admin/catalogue/{id}/sync` answers 202 for one.
  Prices are never requested and money in text is masked - unless the
  catalogue says `include_prices: true` (the agent's `share_prices` in the
  CRM, also sent as `share_prices` at the top of the config): then a store's
  current price / sale / range and a feed's `price` / `sale_price` are kept
  as the item's `price`, and nothing else money-related. A change of that
  flag makes the snapshot stale (read again); until then a copy with prices
  is served without them.
- `more_answers` (2026-12-19, the knowledge base): the company's approved
  answers that didn't fit in `system_prompt` (the CRM writes them whole up to
  about 20,000 characters, then says how many more there are), each
  `{id, title, text}`. With any, the agent gets `search_answers`
  (`knowledge_answers.py`: BM25 over title and texts, Arabic folded the same
  way as the CRM's `AnswerSearch`) whatever its `tools` list says: the
  knowledge base is every agent's, not a skill.
- `approved_answers_only` (2026-12-19): the agent answers questions about the
  business only from approved answers. The runtime leaves out its knowledge
  files, `search_knowledge` and `search_service_manuals`, and its memory (no
  memory tool, no memory brief); the CRM adds the matching instruction to
  `system_prompt`. Tools for the customer's own records and the catalogue
  stay. Checks: `knowledge_answers_checks.py`.
- `handover_summary` (2026-12-19, Step D5; null for ANB's agents): the lines a
  handover must be written as, `[{key, label, hint}]` (Valencia's academy:
  Parent, Child, Asked, Answered, Still open, Next step). `escalate_to_human`
  refuses a reason without every line (saying which are missing), rewrites the
  note in that order and returns the fields as `handover.summary`
  (`[{key, label, value}]`) from `/engage/turn` and `/chat`
  (`handover_summary.py`). The CRM's rules tell the agent the lines.
- `drafts_only` (2026-12-19): the agent writes drafts and never answers a
  customer itself; `/engage/turn` answers 403 for a journey reply (mode
  `reply`) and still writes drafts. The CRM refuses first; Trengo deployments
  of such an agent come with mode `assist`. Checks: `handover_summary_checks.py`.

### Handover (not a CRM endpoint)

`escalate_to_human` re-assigns the Trengo ticket being answered to the
agent's handover team (`handover.trengo_team_id` in the agent config the CRM
serves) with a note: Trengo `POST /tickets/{id}/assign`
`{"type": "team", "team_id": ..., "note": ...}`. The worker then records the
ticket as handed over and never answers it again. There is no booking tool:
a workshop visit is handed over the same way, with the preferred day and
time in the note.

The customer gets one closing message with the handover: anything the note
says they were told (e.g. "our car workshops are closed on Saturdays, so
Monday at 8:00") plus "a colleague will continue here". `CallCenterAgent.send()`
returns every text block of a turn - text written beside a tool call
reaches the customer too - except that after a handover only the first
text is kept (later text is the model narrating the handover).

The worker also hands over by itself, without a model call, when the
customer's unanswered messages include a voice note, photo, video or file
(`trengo.media_kind`: Trengo's `body_type`, or WhatsApp's "Message type
unknown" notice) - the agent can only read text. Nothing is posted; the
note says what was sent. Stickers are answered normally.

The chat API can rehearse a handover for the CRM's eval: `"handover":
"dry_run"` on a read-only customer conversation gives the agent
escalate_to_human back, run against no real ticket, and the response
carries `{"team", "note"}`. There is no live handover through the chat API.

### Acceptance (Part A)

From the agent install (or any machine with this repo + Python):

```bash
export CRM_API_BASE_URL=http://anb-used-vehicles.test/api/agent
export CRM_API_KEY=<the token>
python crm_verify.py --phone <a real customer's phone>          # read-only
python crm_verify.py --phone <same> --create-lead               # + 1 test lead
```

All checks PASS (including "Auth enforcement") → set the same two values
in the agent's `.env` and the agent is live against the CRM. Done.

---

## Part B — Admin module (Knowledge, Manuals, Memory)

The agent ships an Admin API (`admin_api.py`, default `127.0.0.1:8081`,
same server as the CRM). Build three pages in the CRM's admin panel that
call it server-side (backend → localhost; don't call it from the browser).

Auth: `Authorization: Bearer <ADMIN_API_TOKEN>` (from the agent's `.env`;
store it in CRM config).

| Endpoint | Use |
|---|---|
| `GET /admin/status` | dashboard widget: model, store file counts, manual index stats |
| `GET /admin/{store}` | list files — `{"files": [{"name","size","modified"}, ...]}` |
| `GET /admin/{store}/{name}` | download / view file content (raw bytes) |
| `PUT /admin/{store}/{name}` | upload (raw file bytes as request body, **not** multipart) |
| `DELETE /admin/{store}/{name}` | delete |

Stores and what each page should say:

- **`knowledge`** (`.md .txt .csv .json .pdf`) — "Dealership facts the
  agent always knows: hours, policies, promotions, FAQs. Changes apply to
  the next new conversation automatically."
- **`manuals`** (`.md .txt .csv .json .pdf`) — "Full vehicle/service
  manuals. Indexed for search automatically after upload."
- **`memory`** (`.md .txt .json .csv`) — "Notes the agent has learned from
  conversations. View to audit; edit or delete with care." Show file
  content read-only by default with an explicit edit action.

No reload/restart buttons are needed anywhere — the agent picks up all
changes automatically. Upload errors to surface: `401` bad token, `413`
too large (default cap 25 MB), `415` wrong file type for the store.

### Acceptance (Part B)

Upload a file from the CRM page, then `GET /admin/status` shows it counted
(for manuals, listed under `manual_index.sources`); delete it and the
count drops. View a memory file and see the agent's notes.

---

## Organisations (CRM step O1, 2026-12-11)

The CRM became several organisations, each with its own database and address
(ANB = organisation 1 at `crm.anbholding.com`). One runtime serves them all:

- **Every request from the CRM names its organisation** in `X-Organisation`
  (chat, Engage turns, the Admin API, the Trengo ring). No header = the home
  organisation (`CRM_HOME_ORGANISATION`, 1), as before.
- **Calls back into the CRM** go to the home organisation at `CRM_API_BASE_URL`,
  and to any other at the address `GET {CRM_API_BASE_URL}/organisations` lists
  (`{"organisations": [{"id", "api_base_url"}]}`, answered on the operator's
  address only), never at one a request supplies. An organisation the CRM
  doesn't list is refused: 404 from the chat and Admin APIs, an error from a tool.
- **Stores** keep the home organisation's files where they were; another's are
  in `<store>/organisations/<id>/` (same layout inside). The home store never
  lists, serves or accepts uploads into `organisations/`; its shared memory
  notebook hides it. Agent settings, knowledge text, memory notebooks, catalogue
  snapshots and chat sessions are kept per organisation (slugs and ids repeat).
- **Trengo** is ANB's: the webhook refuses a ring naming another organisation.
- An insurance actor grant names the organisation that issued it; the CRM
  ignores it anywhere else (customer scope).

Checks: `organisation_checks.py`.

## Part C — Engage journeys ("Assign to AI agent")

The CRM's Engage inbox lets a journey hand a conversation to an agent. Each
customer message is one call to `chat_api.py`:

```
POST /engage/turn            (Authorization: Bearer <CHAT_API_TOKEN>)
{"agent": "call-center", "channel": "whatsapp", "channel_name": "WhatsApp Motorsports",
 "customer": {"name": "Karim", "phone": "+9613222333"},
 "conversation": [{"from": "customer" | "team" | "journey" | "agent", "text": "..."}],   # oldest first, ends with the customer
 "may_create_leads": false}
→ 200 {"reply": "...", "handover": null | {"team": "...", "note": "..."}, "tools_used": [...], "agent": "call-center"}
```

- A fresh customer-persona agent per turn, fed the whole conversation (like the Trengo Assist drafts): nothing depends on a session surviving between messages.
- Handover is rehearsed (`trengo_dry_run`): `escalate_to_human` touches no ticket and comes back as `handover`; the CRM hands the conversation to its team itself.
- Read-only (no `create_lead`) unless `may_create_leads` is true.
- `engage_turn()` is a plain function (the handler calls it), so it can be checked with a fake agent factory.

## Kickoff prompt for a Claude Code session in the CRM repo

Paste this into `claude` running in `/Users/moetawbi/Sites/anb-used-vehicles`:

> Read the integration spec at
> https://raw.githubusercontent.com/moetawbi/aws-quickstart/claude/automotive-call-center-agent-catotx/automotive-call-center-agent/CRM_INTEGRATION.md
> and implement it in this CRM codebase, following this repo's existing
> framework, routing, auth, and UI conventions:
> **Part A**: the 4 agent-facing REST endpoints (customer search by phone,
> customer by id, create lead, lead by id) with bearer-token auth, mapped
> onto our real customers/vehicles/leads tables.
> **Part B**: three admin pages (Knowledge, Manuals, Memory) that manage
> the agent's stores through its localhost Admin API exactly as specified.
> Store both tokens in this app's configuration, not hardcoded. Then tell
> me the CRM_API_BASE_URL to give the agent, and how to run the spec's
> acceptance checks against this local environment.

When Part A passes `crm_verify.py`, report the base URL + token setup back
to the agent's `.env` (`CRM_API_BASE_URL`, `CRM_API_KEY`) — the agent
switches from mock to live CRM with no code change.
