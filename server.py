"""
server.py - a small program that lets an AI answer questions about PagerDuty:
who is on call, and what incidents are happening.

HOW THE PIECES FIT TOGETHER
    AI model  --(MCP)-->  this server  --(internet)-->  PagerDuty

    - The AI never talks to PagerDuty directly.
    - The AI can only see the "tools" in this file. It reads each tool's description
      (the text in triple quotes right under the tool name!) and decides which tool to use.
    - The tool asks PagerDuty, tidies up the answer, and hands back something short.

RULES I FOLLOWED (these are explained as "tradeoffs" in the README)
    1. READ-ONLY. No tool can change anything in PagerDuty. Looking is safe;
       changing things (like adding a note or reassigning) should need a person to say yes first.
    2. SHORT ANSWERS. We send back only the useful bits, not PagerDuty's giant raw answer.
       Less clutter means the AI makes fewer mistakes.
    3. SAY WHEN A LIST WAS CUT SHORT. If there were more results than we returned, we say so,
       so the AI does not think it has the whole list.
    4. EMPTY IS NOT AN ERROR. "Nobody is on call" and "something broke" are different
       things, so they look different. Errors also say what to try next.
    5. NAMES AND IDs. People say "Payments", but PagerDuty needs an ID code.
       Our tools accept either one, and always show both.
"""

import logging
import re

from mcp.server.mcpserver import MCPServer

import pd_client
from pd_client import PagerDutyError

# This creates the server and gives it a name. The tools below get added to it.
mcp = MCPServer("pagerduty")

# The web library prints a line for every request it makes. That is noisy,
# so we turn it down to only show warnings.
logging.getLogger("httpx").setLevel(logging.WARNING)

# ---------------------------------------------------------------------------
# We open the connection to PagerDuty the FIRST time we need it, not when the
# file loads. Why? So the tests can load this file without needing a real
# password or the internet.
# ---------------------------------------------------------------------------
_client = None


def get_client():
    """Give back the PagerDuty connection, creating it the first time."""
    global _client
    if _client is None:
        _client = pd_client.make_client()
    return _client


# PagerDuty ID codes look like "PAH6793": the letter P, then 5 to 7 letters or numbers.
# We use this pattern to tell an ID apart from a normal name.
_ID_PATTERN = re.compile(r"^P[A-Z0-9]{5,7}$")


# ===========================================================================
# Helper: turn a name a human typed ("payments") into the real PagerDuty service
# ===========================================================================
def _resolve_service(service: str) -> dict:
    """Take a service ID or a name, and find the ONE service it means.

    - If it looks like an ID  -> look it up directly.
    - If it is a name         -> search for it:
        * only one match (or one perfect match) -> use it
        * no matches                            -> say so and suggest what to do
        * several matches                       -> list them, so the AI can ask the user.
          We do NOT guess. Guessing could page the wrong team, which is worse than asking.
    """
    service = (service or "").strip()  # remove spaces; treat "nothing" as an empty text
    if not service:
        raise PagerDutyError("A service name or ID is required. Use find_services to look one up.")

    client = get_client()

    # Looks like an ID code? Then go straight to that service.
    if _ID_PATTERN.match(service):
        return pd_client.get(client, f"/services/{service}")["service"]

    # Otherwise it is a name, so search. We only look at the first 25 matches.
    matches, _ = pd_client.paginate(client, "/services", "services", {"query": service}, max_items=25)
    if not matches:
        raise PagerDutyError(f"No service matches '{service}'. Use find_services with a shorter search word.")

    # If one service has exactly the name that was typed, that is the winner.
    exact = [s for s in matches if s["name"].lower() == service.lower()]
    if len(exact) == 1:
        return exact[0]
    if len(matches) == 1:
        return matches[0]

    # Too many possible matches. Show up to 10 of them and ask which one is meant.
    names = ", ".join(f"{s['name']} ({s['id']})" for s in matches[:10])
    raise PagerDutyError(f"'{service}' matches several services: {names}. Ask which one is meant, or pass the ID.")


def _describe_policy(policy_ref: dict) -> dict:
    """Explain the "escalation policy" in simple terms.

    An escalation policy is the plan for "who do we call first, and who next if
    they do not answer?". It is a list of steps, called levels:
      Level 1 gets paged first. If nobody answers within some minutes, level 2 gets
      paged, and so on.
    """
    out = {"id": policy_ref["id"], "name": policy_ref["summary"]}
    try:
        policy = pd_client.get(get_client(), f"/escalation_policies/{policy_ref['id']}")["escalation_policy"]
    except PagerDutyError as exc:
        # These details are a bonus. If we cannot get them, we still want to give
        # the main on-call answer, so we note the problem and carry on.
        out["levels_error"] = str(exc)
        return out
    out["repeats_if_unanswered"] = policy.get("num_loops", 0)  # how many extra times the whole chain starts over
    out["levels"] = [
        {
            "level": number,
            "minutes_before_next_level": rule.get("escalation_delay_in_minutes"),
            # Each step pages either a person ("user") or a whole rota ("schedule").
            "pages": [{"type": t["type"].replace("_reference", ""), "name": t["summary"]} for t in rule.get("targets", [])],
        }
        # enumerate(..., start=1) numbers the steps 1, 2, 3 instead of 0, 1, 2
        for number, rule in enumerate(policy.get("escalation_rules", []), start=1)
    ]
    return out


def _contact_text(method: dict) -> str:
    """Turn one contact method into easy text, like '+1 4155550009' or an email address."""
    address = method.get("address", "")
    country = method.get("country_code")
    return f"+{country} {address}" if country else address


# ===========================================================================
# TOOL 0 (a helper for the AI): find services
# ===========================================================================
@mcp.tool()
def find_services(query: str = "") -> dict:
    """Search PagerDuty services by name and return their IDs.

    Use this first when you only have a service name (like "Payments") and need
    to confirm the exact service. Leave `query` empty to list all services.
    """
    services, truncated = pd_client.paginate(
        get_client(), "/services", "services", {"query": query} if query else {}, max_items=100
    )
    return {
        "summary": f"{len(services)} service(s) found" + (" (more exist, narrow the search)" if truncated else ""),
        "truncated": truncated,
        # For each service we keep just three things: its ID, its name and its escalation policy.
        "services": [
            {"id": s["id"], "name": s["name"], "escalation_policy": s["escalation_policy"]["summary"]}
            for s in services
        ],
    }


# ===========================================================================
# TOOL 1: who is on call for a service?
# ===========================================================================
@mcp.tool()
def get_oncall(service: str) -> dict:
    """Return who is on call RIGHT NOW for a service, with contact details.

    Input: a service name (e.g. "Widget Pro Beta") or a service ID (e.g. "PG6HW8H").
    Output: the people on call grouped by escalation level. Level 1 is paged
    first; level 2 is paged if level 1 does not respond, and so on.
    Each person has first/last name and email / phone / SMS contact methods.
    The answer also describes the service's escalation policy: who is paged at
    each level and how many minutes pass before it moves to the next level.
    If nobody is on call, the answer says so explicitly (it is not an error).
    """
    try:
        svc = _resolve_service(service)
        policy = svc["escalation_policy"]  # a service gets paged through its escalation policy

        # earliest=true means "only who is on call NOW", not people whose shifts start later.
        entries, truncated = pd_client.paginate(
            get_client(), "/oncalls", "oncalls",
            {"escalation_policy_ids[]": policy["id"], "earliest": "true"}, max_items=100,
        )

        # We put the escalation plan in the answer too, so it explains what happens
        # if the first person does not respond.
        base = {"service": {"id": svc["id"], "name": svc["name"]},
                "escalation_policy": _describe_policy(policy)}

        if not entries:
            # Nobody is on call. That is a normal answer, not an error, so we say it in words.
            return {**base, "on_call": [],
                    "summary": f"Nobody is on call for {svc['name']} right now (the lookup worked; the schedule has no one on shift)."}

        # Look up each person's contact details ONCE, even if they appear twice in the list.
        people: dict[str, dict] = {}
        for entry in entries:
            uid = entry["user"]["id"]
            if uid not in people:
                user = pd_client.get(get_client(), f"/users/{uid}", {"include[]": "contact_methods"})["user"]
                people[uid] = user

        on_call = []
        # Sort so level 1 comes first, then level 2, and so on.
        for entry in sorted(entries, key=lambda e: e.get("escalation_level") or 0):
            user = people[entry["user"]["id"]]
            full_name = user.get("name", entry["user"]["summary"])
            first, _, last = full_name.partition(" ")  # split "Kyle Martinez" into "Kyle" and "Martinez"
            methods = user.get("contact_methods", [])
            on_call.append({
                "escalation_level": entry.get("escalation_level"),
                "first_name": first,
                "last_name": last,
                "email": user.get("email"),
                # Keep only the phone numbers / text-message numbers from their contact methods.
                "phone": [_contact_text(m) for m in methods if m["type"] == "phone_contact_method"],
                "sms": [_contact_text(m) for m in methods if m["type"] == "sms_contact_method"],
                "shift_start": entry.get("start"),  # None means they are always on call (no shift times)
                "shift_end": entry.get("end"),
            })

        return {**base, "on_call": on_call, "truncated": truncated,
                "summary": f"{len(on_call)} on call for {svc['name']}; level 1 is paged first."}

    except PagerDutyError as exc:
        # Something went wrong. Return a short message the AI can read and act on.
        return {"error": str(exc)}


# ===========================================================================
# TOOL 2: open incidents (all of them, or just for one service)
# ===========================================================================
def _incident_row(i: dict) -> dict:
    """Pick out the few facts about an incident that are worth showing in a list."""
    return {
        "id": i["id"],
        "number": i.get("incident_number"),
        "title": i.get("title"),
        "status": i.get("status"),          # triggered = nobody has looked yet; acknowledged = someone is on it
        "urgency": i.get("urgency"),        # high or low
        "priority": (i.get("priority") or {}).get("summary"),
        "service": (i.get("service") or {}).get("summary"),
        "created_at": i.get("created_at"),
        "assigned_to": [a["assignee"]["summary"] for a in i.get("assignments", [])],
        "acknowledged_by": [a["acknowledger"]["summary"] for a in i.get("acknowledgements", [])],
    }


@mcp.tool()
def list_open_incidents(service: str = "", urgency: str = "", limit: int = 25) -> dict:
    """List incidents that are still open (status 'triggered' or 'acknowledged').

    Optional filters:
      service - a service name or ID; only that service's incidents.
      urgency - "high" or "low".
      limit   - how many to return (1-100, default 25).
    Each incident shows who it is assigned to and who has acknowledged it, so
    you can tell whether anyone is already working on it. If there are none,
    the answer says "no open incidents" (that is a normal result, not an error).
    """
    try:
        # Keep the limit between 1 and 100, so we never ask for something silly.
        limit = max(1, min(int(limit), 100))
        urgency = urgency.strip().lower()  # so "HIGH" and "high" both work
        if urgency and urgency not in ("high", "low"):
            raise PagerDutyError("urgency must be 'high' or 'low' (or leave it empty).")

        params = {
            "statuses[]": ["triggered", "acknowledged"],  # these two statuses mean "still open"
            # IMPORTANT: by default PagerDuty only looks at the LAST MONTH. An incident that
            # has been open for longer would be hidden without any warning!
            # "date_range": "all" tells it to look at everything.
            "date_range": "all",
            "sort_by": "created_at:desc",  # newest first
        }
        label = "all services"
        if service.strip():
            svc = _resolve_service(service)
            params["service_ids[]"] = [svc["id"]]
            label = svc["name"]
        if urgency:
            params["urgencies[]"] = [urgency]

        incidents, truncated = pd_client.paginate(get_client(), "/incidents", "incidents", params, max_items=limit)

        if not incidents:
            # Nothing is open. Good news, and a normal answer (not an error).
            return {"incidents": [], "count": 0, "truncated": False,
                    "summary": f"No open incidents for {label}" + (f" with {urgency} urgency." if urgency else ".")}

        # Count the incidents nobody has looked at yet ("triggered" = not acknowledged).
        unacked = sum(1 for i in incidents if i.get("status") == "triggered")
        return {
            "count": len(incidents),
            "truncated": truncated,
            "summary": f"{len(incidents)} open incident(s) for {label}; {unacked} not yet acknowledged."
                       + (" More exist than shown; narrow the filters." if truncated else ""),
            "incidents": [_incident_row(i) for i in incidents],
        }
    except PagerDutyError as exc:
        return {"error": str(exc)}


# ===========================================================================
# TOOL 3: everything you need to START looking into one incident
# ===========================================================================
def _safe(label: str, fn):
    """Run one small lookup. If it fails, mark just THAT part as an error and keep going.

    Example: if "recent changes" fails, we still want to show the notes and the
    timeline. One broken part should not throw away the whole answer.
    """
    try:
        return fn()
    except PagerDutyError as exc:
        return {"error": f"{label}: {exc}"}


@mcp.tool()
def get_incident_context(incident_id: str) -> dict:
    """Get what an engineer needs to START investigating one incident.

    Input: an incident ID (like "PMN3VMG"), taken from list_open_incidents.
    Output: the incident itself, who is assigned and who acknowledged it, the
    notes responders wrote, the alerts behind it, a short timeline of what
    happened (newest first), and recent changes (for example deployments)
    near the incident. A section may say "error" if only that part failed.
    """
    incident_id = (incident_id or "").strip()
    if not incident_id:
        return {"error": "incident_id is required. Get one from list_open_incidents."}

    client = get_client()
    try:
        # First, get the incident itself. If this fails there is nothing else to look up.
        inc = pd_client.get(client, f"/incidents/{incident_id}")["incident"]
    except PagerDutyError as exc:
        return {"error": str(exc)}

    # Below are four small helper functions, one for each extra piece of information.
    # Each one asks PagerDuty and keeps only the useful bits (at most 20 items, 10 for changes).

    def notes():
        # Notes are messages the people working on the incident wrote.
        items, cut = pd_client.paginate(client, f"/incidents/{incident_id}/notes", "notes", max_items=20)
        return {"truncated": cut, "items": [
            {"by": (n.get("user") or {}).get("summary"), "at": n.get("created_at"), "text": n.get("content")}
            for n in items]}

    def alerts():
        # Alerts are the warnings from monitoring tools that caused the incident.
        items, cut = pd_client.paginate(client, f"/incidents/{incident_id}/alerts", "alerts", max_items=20)
        return {"truncated": cut, "items": [
            {"id": a["id"], "status": a.get("status"), "severity": a.get("severity"),
             "summary": a.get("summary"), "at": a.get("created_at")} for a in items]}

    def timeline():
        # The timeline is a diary of what happened: triggered, notified, acknowledged, resolved...
        items, cut = pd_client.paginate(client, f"/incidents/{incident_id}/log_entries", "log_entries", max_items=20)
        return {"truncated": cut, "items": [
            {"at": e.get("created_at"), "what": e.get("summary")} for e in items]}

    def changes():
        # Recent changes (like a new software release) close to the incident.
        # Often the cause of a problem is "something changed just before it broke".
        items, cut = pd_client.paginate(client, f"/incidents/{incident_id}/related_change_events",
                                        "change_events", max_items=10)
        return {"truncated": cut, "items": [
            {"at": c.get("timestamp"), "what": c.get("summary"), "source": c.get("source")} for c in items]}

    # Put everything together. Each part runs through _safe, so one failure
    # does not spoil the rest.
    return {
        "incident": {
            **_incident_row(inc),
            "description": inc.get("description"),
            "resolved_at": inc.get("resolved_at"),
            "escalation_policy": (inc.get("escalation_policy") or {}).get("summary"),
            "link": inc.get("html_url"),
        },
        "notes": _safe("notes", notes),
        "alerts": _safe("alerts", alerts),
        "timeline_newest_first": _safe("timeline", timeline),
        "recent_changes": _safe("recent changes", changes),
    }


# This part only runs when you start this file directly (python server.py).
if __name__ == "__main__":
    mcp.run()  # start the server. An AI app (Claude, Cursor, or demo.py) can now talk to it.
