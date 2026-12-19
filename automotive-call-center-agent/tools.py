"""Tools the automotive call center agent can call.

Each tool is a plain typed function decorated with ``@beta_tool``; the
Anthropic SDK generates the JSON schema from the signature and docstring
and drives the execute-and-loop cycle via the tool runner.

Every tool returns a JSON string so results are unambiguous for the model.
Failures are returned as ``{"error": ...}`` payloads rather than raised,
so the model can recover conversationally (ask the caller to re-spell a
VIN, hand over to a person, etc.).

Vehicle, service-history and recall answers come from the CRM client
(crm.py) - the live CRM in production, the demo data in data_store.py only
when no CRM is configured. A handover is a Trengo action: it re-assigns the
ticket being answered to the agent's handover team.
"""

from __future__ import annotations

import json

from anthropic import beta_tool

import agent_context
import handover_summary
import catalogue
import knowledge_answers
import retrieval
import trengo
from crm import LEAD_TYPES, CurrentCRM

# CRM backend: RestCRM when CRM_API_BASE_URL is set, MockCRM otherwise - the
# client of the request's organisation (crm.CurrentCRM).
CRM = CurrentCRM()


def _json(payload) -> str:
    return json.dumps(payload, indent=2)


@beta_tool
def lookup_customer(phone: str) -> str:
    """Look up a customer record in the CRM by phone number.

    Args:
        phone: The caller's phone number, e.g. "+15551230001" or "555-123-0001".
    """
    return _json(CRM.find_customer_by_phone(phone))


@beta_tool
def get_customer_details(customer_id: str) -> str:
    """Fetch a customer's full CRM record (contact info, owned vehicles) by ID.

    Args:
        customer_id: The customer's CRM ID, e.g. "C-1001".
    """
    return _json(CRM.get_customer(customer_id))


@beta_tool
def get_vehicle(vin: str, customer_id: str = "") -> str:
    """Get a vehicle's details from the CRM: make, model, year, and its Ford
    Protect cover if it has one. It has no warranty, service history or
    recall information - hand those questions to a colleague.

    With a customer, pass their customer_id from lookup_customer - the CRM
    only shares vehicles on the identified customer's own account.

    Args:
        vin: The vehicle's chassis number (VIN), usually 17 characters.
        customer_id: The identified customer's ID, from lookup_customer.
    """
    return _json(CRM.get_vehicle(vin.strip(), str(customer_id or "").strip()))


@beta_tool
def get_service_history(vin: str) -> str:
    """STAFF ONLY. List a vehicle's completed workshop visits recorded in the
    CRM, newest first: job card, type of work and dates - not each job, and no
    prices. The CRM refuses it in a customer conversation.

    Args:
        vin: The vehicle's chassis number (VIN).
    """
    return _json(CRM.get_service_history(vin.strip()))


@beta_tool
def check_recalls(vin: str) -> str:
    """STAFF ONLY. The recall campaigns the CRM's Recalls module has for a
    vehicle, and whether each repair is done or booked. An empty result means
    none is recorded in the CRM, not that the vehicle has none. The CRM
    refuses it in a customer conversation.

    Args:
        vin: The vehicle's chassis number (VIN).
    """
    return _json(CRM.check_recalls(vin.strip()))


@beta_tool
def escalate_to_human(reason: str, priority: str = "normal", customer_id: str = "") -> str:
    """Hand this conversation to ANB's team. It re-assigns the Trengo
    conversation to the agent's handover team with your note, and you stop
    replying on it - a colleague continues in the same conversation.

    Use for: booking or changing a workshop visit, warranty, recall or
    service-history questions, workshop prices, disputes, complaints,
    anything involving an accident, injury or an unsafe vehicle, requests for
    a manager, or anything the other tools cannot do.

    Write ONE closing message to the customer - anything they need to know
    (for example that the branch they asked for is closed that day and where
    they can go instead) and that a colleague will continue here shortly -
    either together with this call or right after it, never both.

    Args:
        reason: Everything the colleague needs so the customer never repeats
            themselves - what they want, which vehicle, and for a workshop
            visit their preferred day and time.
        priority: "normal", "high", or "urgent" (urgent = safety-related).
        customer_id: The identified customer's ID, if they were identified.
    """
    if priority not in ("normal", "high", "urgent"):
        priority = "normal"
    if not reason.strip():
        return _json({"error": "Write the reason for the colleague taking over."})

    # An agent whose CRM config asks for a structured summary (Valencia's academy
    # agent) writes the reason as its lines, every one filled.
    summary_fields = handover_summary.fields(agent_context.get_agent_config())
    summary: list[dict] = []
    if summary_fields:
        summary, missing = handover_summary.parse(reason, summary_fields)
        if missing:
            return _json({"error": "Write the reason as the handover summary, one line each, in this order: "
                                   + handover_summary.template(summary_fields)
                                   + ". Missing: " + ", ".join(missing)
                                   + '. Write "not given" for anything you don\'t know.'})
        reason = handover_summary.note_text(summary)

    ticket_id = agent_context.get_trengo_ticket_id()
    if not ticket_id:
        return _json({"error": "There is no live Trengo conversation to hand over here. Give the "
                               "customer ANB's main number from the knowledge base instead."})

    # In Engage the CRM moves the conversation to its own team after the
    # turn: no Trengo team needed, and Trengo is never called.
    engage_team = agent_context.engage_team()
    handover = (agent_context.get_agent_config() or {}).get("handover") or {}
    team_id = handover.get("trengo_team_id")
    if not team_id and not engage_team:
        return _json({"error": "No handover team is set for this agent in the CRM. Give the customer "
                               "ANB's main number from the knowledge base instead."})
    team = engage_team or handover.get("trengo_team_name") or f"team {team_id}"

    note = "\n".join(filter(None, [
        f"AI agent handover ({priority})",
        reason.strip(),
        f"CRM customer {customer_id.strip()}" if str(customer_id or "").strip() else "",
    ]))
    if engage_team or agent_context.trengo_dry_run():
        result = {}
    else:
        result = trengo.TrengoClient().assign_ticket(ticket_id, int(team_id), note)
    if isinstance(result, dict) and "error" in result:
        return _json(result)

    agent_context.mark_handed_over(team, note, summary)
    # The colleague reads the note as what the customer was told, so the
    # last reply must carry anything the note says was advised.
    return _json({"handed_over": True, "team": team,
                  "next": "If you wrote your closing message together with this call, you are done - "
                          "write nothing more. Otherwise write it now: anything your reason says the "
                          "customer was told or advised that they have not actually seen from you yet "
                          "(for example that the branch is closed that day and where to go instead), "
                          "and that a colleague will continue this conversation here shortly. Then "
                          "stop: you will not answer anything further on this conversation."})


@beta_tool
def create_lead(
    name: str,
    phone: str,
    lead_type: str,
    interest: str,
    email: str = "",
    customer_id: str = "",
    notes: str = "",
) -> str:
    """Create a sales/service lead in the CRM so the right team follows up.

    Use when a caller expresses buying interest (new/used vehicle, test
    drive, trade-in, service contract) - whether or not they are an
    existing customer. Always confirm the details with the caller and get
    their consent to be contacted before creating the lead.

    Args:
        name: The caller's full name.
        phone: The caller's callback phone number.
        lead_type: One of "new_vehicle", "used_vehicle", "trade_in",
            "test_drive", "service_contract", "accessories", "parts", or "other".
        interest: What they are interested in, e.g. "2026 F-150 Lariat, financing".
        email: The caller's email address, if they offered one.
        customer_id: The existing CRM customer ID, if the caller was identified.
        notes: Anything else useful for the sales team (timeline, budget, trade-in vehicle).
    """
    if lead_type not in LEAD_TYPES:
        return _json({"error": f"Invalid lead_type '{lead_type}'. Use one of: {', '.join(LEAD_TYPES)}."})
    if not name.strip() or not phone.strip() or not interest.strip():
        return _json({"error": "name, phone, and interest are all required to create a lead."})
    lead = {
        "name": name.strip(),
        "phone": phone.strip(),
        "lead_type": lead_type,
        "interest": interest.strip(),
        "email": email.strip(),
        "customer_id": customer_id.strip(),
        "notes": notes.strip(),
        "source": "call_center",
    }
    result = CRM.create_lead(lead)
    if "error" in result:
        return _json(result)
    return _json({"created": True, "lead": result})


@beta_tool
def get_lead(lead_id: str) -> str:
    """Fetch a lead from the CRM to check its status.

    Args:
        lead_id: The lead's CRM ID, e.g. "L-3001".
    """
    return _json(CRM.get_lead(lead_id))


@beta_tool
def search_service_manuals(query: str, max_results: int = 4) -> str:
    """Search the dealership's service and owner manuals for technical
    information: fluid capacities and specs, torque values, maintenance
    schedules, warning lamp meanings, towing limits, feature operation.

    Returns the most relevant manual passages with their source file and
    section. Quote specs exactly as written; if nothing relevant comes
    back, say the manuals don't cover it rather than guessing.

    Args:
        query: What to look for, with specifics - vehicle, system, and
            measurement, e.g. "F-150 lug nut torque" or "EcoBoost coolant capacity".
        max_results: How many passages to return (1-8, default 4).
    """
    # The answering agent's manuals: shared ones plus its own folder.
    index = retrieval.get_index(agent_context.get_agent_slug())
    if not index.chunks:
        return _json({"error": "No service manuals are loaded.", "results": []})
    max_results = max(1, min(max_results, 8))
    results = [
        {
            "source": chunk.source,
            "section": chunk.section,
            "relevance": round(score, 2),
            "text": chunk.text,
        }
        for score, chunk in index.search(query, k=max_results)
    ]
    if not results:
        return _json({"results": [], "note": "No manual passages matched this query."})
    return _json({"results": results})


@beta_tool
def search_knowledge(query: str, max_results: int = 4) -> str:
    """Search ANB's knowledge sources - pages from ANB's websites and other
    pages added in the CRM - for anything the knowledge base in your
    instructions does not cover: model line-ups and trims, offers, services,
    policies, frequently asked questions.

    Returns the most relevant passages with the page's title and address.
    Answer only from what comes back; if nothing relevant does, say you are
    not sure and offer a colleague rather than guessing. You may give the
    customer a page's address when it helps them.

    Args:
        query: What to look for, with specifics, e.g. "Mazda CX-30 trims"
            or "car rental requirements".
        max_results: How many passages to return (1-8, default 4).
    """
    # The answering agent's sources: shared ones plus its own folder.
    index = retrieval.get_index(agent_context.get_agent_slug(), retrieval.sources_dir())
    if not index.chunks:
        return _json({"results": [], "note": "No knowledge sources are loaded."})
    max_results = max(1, min(max_results, 8))
    results = [
        {
            "page": chunk.title or chunk.source,
            "url": chunk.url or None,
            "section": chunk.section,
            "relevance": round(score, 2),
            "text": chunk.text,
        }
        for score, chunk in index.search(query, k=max_results)
    ]
    if not results:
        return _json({"results": [], "note": "Nothing in the knowledge sources matched this query."})
    return _json({"results": results})


@beta_tool
def search_answers(query: str, max_results: int = 4) -> str:
    """Search the business's other approved answers: the knowledge base's
    answers that did not fit in your instructions (the "Quick answers" there
    are only part of them). Use it before you say you don't know something
    about the business - what it offers, programmes, schedules, places,
    policies, offers.

    Returns the matching answers with their titles. They are approved: quote
    them as they are. If nothing relevant comes back, don't guess - say a
    colleague will confirm.

    Args:
        query: What the customer asked, in their words or yours, e.g.
            "trial session for a 6 year old" or "حجز حصة تجريبية".
        max_results: How many answers to return (1-8, default 4).
    """
    config = agent_context.get_agent_config()
    if not knowledge_answers.more_answers(config):
        return _json({"results": [], "note": "There are no more approved answers than those in your instructions."})
    results = knowledge_answers.search(config, query, k=max(1, min(max_results, 8)))
    if not results:
        return _json({"results": [], "note": "No approved answer matches this. Don't answer from general "
                                             "knowledge: say a colleague will confirm."})
    return _json({"results": results})


# -- insurance ------------------------------------------------------------------
# Read-only. What comes back is decided by the CRM from the conversation's actor
# grant: a staff member sees what their own CRM permissions allow (including
# commission figures only with "view policy commissions"), while a customer
# conversation gets their own cover in customer-safe terms.


@beta_tool
def get_customer_insurance(customer_id: str) -> str:
    """Look up the insurance policies the dealership holds for a customer.

    Use after identifying the caller with lookup_customer. Answer whether a
    vehicle is covered from the returned "cover_state" field, NOT from
    "status": the CRM's status column is frequently stale, and cover_state
    reconciles it against the policy dates. When cover_state is "expired",
    the customer is not covered no matter what status says.

    Args:
        customer_id: The CRM customer ID, as returned by lookup_customer.
    """
    result = CRM.get_insurance_policies(str(customer_id).strip())
    if "error" in result:
        return _json(result)
    policies = result.get("data") or []
    if not policies:
        return _json({"policies": [], "note": f"No insurance policies on file for customer {customer_id}."})
    return _json({"policies": policies})


@beta_tool
def get_insurance_policy(policy_number: str) -> str:
    """Look up one insurance policy by its policy number.

    Only for an actual policy number, which contains letters and usually a
    slash - "MIF/895342", "MLF/1430198". A bare run of digits is NOT a policy
    number: 7-8 digits is a Lebanese phone number (use lookup_customer) and a
    short number on its own is usually a customer ID (use
    get_customer_details). Do not guess with this tool.

    Read cover from "cover_state", not "status" (see get_customer_insurance).

    Args:
        policy_number: The policy number as printed on the policy, e.g. "MIF/895342".
    """
    return _json(CRM.get_insurance_policy(str(policy_number).strip()))


@beta_tool
def list_insurance_products(insurance_type: str = "") -> str:
    """List the motor insurance products and plans the dealership can sell,
    with what each one covers. Use for "what insurance do you offer?" and
    "what does comprehensive include?". Contains no prices - premiums depend
    on the vehicle, so use quote_insurance for those.

    Args:
        insurance_type: Optional filter, e.g. "comprehensive", "obligatory",
            "third_party". Leave empty for everything.
    """
    return _json(CRM.get_insurance_catalogue(str(insurance_type or "").strip()))


@beta_tool
def quote_insurance(
    make: str,
    model: str,
    year: int,
    value: float,
    vehicle_type: str = "private",
    deductible: float | None = None,
    policy_period: int = 12,
    driver_age: int | None = None,
) -> str:
    """Price motor insurance for a vehicle across every eligible plan,
    cheapest first.

    The figures are INDICATIVE: nothing is saved and there is no quote
    reference. Always say the price is indicative and subject to confirmation,
    and never promise a premium as final. If the caller wants a firm quote,
    offer to have the insurance team follow up.

    Args:
        make: Vehicle make, e.g. "Ford".
        model: Vehicle model, e.g. "F-150".
        year: Model year, e.g. 2022.
        value: The vehicle's insured value in USD. Ask the caller if unknown -
            do not guess, it drives the whole premium.
        vehicle_type: "private", "commercial", "motorcycle" etc. Defaults to private.
        deductible: Optional deductible the caller wants, in USD.
        policy_period: Months of cover, normally 12.
        driver_age: Optional age of the main driver.
    """
    payload = {
        "make": make.strip(),
        "model": model.strip(),
        "year": int(year),
        "value": float(value),
        "vehicle_type": (vehicle_type or "private").strip(),
        "policy_period": int(policy_period or 12),
    }
    if deductible is not None:
        payload["deductible"] = float(deductible)
    if driver_age is not None:
        payload["driver_age"] = int(driver_age)
    return _json(CRM.quote_insurance(payload))


# -- catalogue -------------------------------------------------------------------


@beta_tool
def search_catalogue(query: str = "", brand: str = "", model: str = "", min_year: int = 0) -> str:
    """Search the products and vehicles this agent has been given a catalogue
    of (configured on the agent in the CRM - a stock XML feed or a web shop).

    Use it for "do you have a ...?", "what Ford pickups do you have?",
    "anything from 2020 or newer?". Recommend from what it returns and share
    the item's link when there is one.

    Items carry a `price` only when this agent is allowed to share prices:
    then quote that price exactly as given, with its currency, as the current
    website price. An item without a `price` has no price you may give: do not
    state, estimate or hint at one - say the team will confirm the price and
    availability, and offer to have them follow up. Stock can sell at any
    time, so never promise a unit is still available.

    Args:
        query: Free-text description of what the customer wants, e.g. "pickup 4x4".
        brand: Optional brand/make filter, e.g. "Ford".
        model: Optional model filter, e.g. "Ranger".
        min_year: Optional earliest model year, e.g. 2020. 0 means no limit.
    """
    config = agent_context.get_agent_config() or {}
    catalogues = [c for c in (config.get("catalogues") or []) if catalogue.source_of(c)]
    if not catalogues:
        return _json({"results": [], "note": "No catalogue is configured for this agent. "
                                             "Offer to have the sales team help instead."})
    result = catalogue.search(catalogues, query=query, brand=brand, model=model,
                              min_year=int(min_year) or None)
    if not result["results"] and result["unavailable_catalogues"]:
        result["note"] = ("The catalogue could not be loaded right now. Do not guess what is in stock "
                          "- offer to have the sales team confirm.")
    return _json(result)


# The full tool surface handed to the tool runner.
TOOLS = [
    lookup_customer,
    get_customer_details,
    create_lead,
    get_lead,
    search_service_manuals,
    search_knowledge,
    search_catalogue,
    get_customer_insurance,
    get_insurance_policy,
    list_insurance_products,
    quote_insurance,
    get_vehicle,
    get_service_history,
    check_recalls,
    escalate_to_human,
]

# The read-only subset, for internal (staff) conversations in the CRM chat.
# Lead creation and handovers are withheld so that a staff member exploring
# the agent can never write to the CRM or Trengo by accident. Keep in
# sync with TOOLS when adding a read tool.
READ_ONLY_TOOLS = [
    lookup_customer,
    get_customer_details,
    get_lead,
    search_service_manuals,
    search_knowledge,
    search_catalogue,
    get_customer_insurance,
    get_insurance_policy,
    list_insurance_products,
    quote_insurance,
    get_vehicle,
    get_service_history,
    check_recalls,
]
