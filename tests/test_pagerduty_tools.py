"""
Tests for the PagerDuty tools.

A test is a small program that checks our code does what we expect.
If we change something later and break it by accident, a test turns red and tells us.

HOW THESE TESTS WORK
  We never talk to the real PagerDuty. Instead we use a FAKE PagerDuty that
  just returns answers we wrote ourselves. This has three good points:
    - it is fast (no waiting for the internet),
    - it is free and safe (nothing real is touched),
    - we can force rare problems on purpose (too many requests, nobody on call,
      a server error) to check we handle them well.
"""

import httpx
import pytest

import pd_client
import server
from pd_client import PagerDutyError


# ---------------------------------------------------------------- helpers ---
def fake_pagerduty(routes: dict):
    """Build a pretend PagerDuty.

    `routes` is a list of "if asked for THIS address, answer with THAT":
        {address: (status_code, answer)}
    It also keeps a list of every question it was asked, so a test can check
    what our code really asked for.
    """
    seen = []  # every request our code makes ends up in here

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        # If the address is not in our list, pretend it does not exist (404).
        status, body = routes.get(request.url.path, (404, {"error": {"message": "not in fake"}}))
        return httpx.Response(status, json=body)

    client = pd_client.make_client(token="test-token", transport=httpx.MockTransport(handler))
    return client, seen


@pytest.fixture
def use_fake(monkeypatch):
    """Switch our server over to the fake PagerDuty, just for one test.

    (A "fixture" is a helper that tests can ask for by name. "monkeypatch" swaps
    something for the test and puts it back afterwards.)
    """
    def _use(routes):
        client, seen = fake_pagerduty(routes)
        monkeypatch.setattr(server, "_client", client)
        return seen
    return _use


NO_WAIT = lambda seconds: None  # a pretend "sleep" that does not wait, so tests stay fast

# A made-up service we reuse in many tests.
SERVICE = {"id": "PSVC001", "name": "Payments", "escalation_policy": {"id": "PEP0001", "summary": "Payments EP"}}


# ============================================================ pd_client =====
# These tests check the "helper" file: pages, retries and error messages.
def test_paginate_collects_every_page():
    # The fake gives page 1 (items 1, 2, and "more is coming"), then page 2 (item 3, "that's all").
    pages = iter([
        {"things": [1, 2], "more": True},
        {"things": [3], "more": False},
    ])
    client = pd_client.make_client(token="t", transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json=next(pages))))
    items, truncated = pd_client.paginate(client, "/things", "things", max_items=100)
    assert items == [1, 2, 3]    # we got items from BOTH pages
    assert truncated is False    # and nothing was left behind


def test_paginate_stops_at_cap_and_says_there_was_more():
    # The fake always says "there is more". We only want 3, so we must stop and warn.
    client = pd_client.make_client(token="t", transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"things": [1, 2, 3], "more": True})))
    items, truncated = pd_client.paginate(client, "/things", "things", max_items=3)
    assert items == [1, 2, 3]
    assert truncated is True  # the AI must be told the list was cut short


def test_rate_limit_is_retried_then_succeeds():
    # First answer: "slow down" (429). Second answer: success. We should wait, then get the success.
    answers = iter([httpx.Response(429, headers={"ratelimit-reset": "1"}), httpx.Response(200, json={"ok": 1})])
    client = pd_client.make_client(token="t", transport=httpx.MockTransport(lambda req: next(answers)))
    assert pd_client.get(client, "/x", _sleep=NO_WAIT) == {"ok": 1}


def test_rate_limit_gives_up_with_clear_message():
    # PagerDuty keeps saying "slow down". After a few tries we stop and explain.
    client = pd_client.make_client(token="t", transport=httpx.MockTransport(lambda req: httpx.Response(429)))
    with pytest.raises(PagerDutyError, match="rate-limiting"):
        pd_client.get(client, "/x", _sleep=NO_WAIT)


def test_server_error_is_retried():
    # 503 means PagerDuty had a temporary problem. We try again and it works.
    answers = iter([httpx.Response(503), httpx.Response(200, json={"ok": 2})])
    client = pd_client.make_client(token="t", transport=httpx.MockTransport(lambda req: next(answers)))
    assert pd_client.get(client, "/x", _sleep=NO_WAIT) == {"ok": 2}


# This one test runs three times, once for each error code, checking the message we give.
@pytest.mark.parametrize("status, words", [(401, "token was rejected"), (403, "not allowed"), (404, "Not found")])
def test_errors_become_plain_sentences(status, words):
    client = pd_client.make_client(token="t", transport=httpx.MockTransport(lambda req: httpx.Response(status)))
    with pytest.raises(PagerDutyError, match=words):
        pd_client.get(client, "/x", _sleep=NO_WAIT)


def test_missing_token_fails_early_with_clear_message(monkeypatch):
    # Pretend the password (token) was never set. We should be told clearly, straight away.
    monkeypatch.delenv("PAGERDUTY_API_TOKEN", raising=False)
    with pytest.raises(PagerDutyError, match="PAGERDUTY_API_TOKEN is not set"):
        pd_client.make_client()


# ============================================================ get_oncall ====
# These tests check the "who is on call?" tool.
def oncall_routes(oncalls):
    """Fake PagerDuty answers for the on-call tool: one service, some on-call entries, two people."""
    return {
        "/services": (200, {"services": [SERVICE], "more": False}),
        "/oncalls": (200, {"oncalls": oncalls, "more": False}),
        # Ada has an email, a phone and a text-message number.
        "/users/PUSR001": (200, {"user": {"name": "Ada Lovelace", "email": "ada@example.com", "contact_methods": [
            {"type": "email_contact_method", "address": "ada@example.com"},
            {"type": "phone_contact_method", "address": "4155550001", "country_code": 1},
            {"type": "sms_contact_method", "address": "4155550001", "country_code": 1}]}}),
        # Alan has no phone at all.
        "/users/PUSR002": (200, {"user": {"name": "Alan Turing", "email": "alan@example.com", "contact_methods": []}}),
    }


def test_oncall_returns_names_contacts_and_orders_by_level(use_fake):
    # We list level 2 first on purpose, to check the tool puts level 1 at the top.
    use_fake(oncall_routes([
        {"user": {"id": "PUSR002", "summary": "Alan Turing"}, "escalation_level": 2, "start": None, "end": None},
        {"user": {"id": "PUSR001", "summary": "Ada Lovelace"}, "escalation_level": 1, "start": None, "end": None},
    ]))
    result = server.get_oncall("Payments")
    first, second = result["on_call"]
    assert (first["first_name"], first["last_name"], first["escalation_level"]) == ("Ada", "Lovelace", 1)
    assert first["email"] == "ada@example.com"
    assert first["phone"] == ["+1 4155550001"] and first["sms"] == ["+1 4155550001"]
    assert second["escalation_level"] == 2  # level 2 comes after level 1
    assert second["phone"] == []            # no phone number gives an empty list, not a crash


def test_oncall_explains_the_escalation_policy(use_fake):
    # The plan: level 1 = Ada (wait 30 minutes), level 2 = the "Managers" rota (wait 60 minutes).
    routes = oncall_routes([{"user": {"id": "PUSR001", "summary": "Ada Lovelace"}, "escalation_level": 1}])
    routes["/escalation_policies/PEP0001"] = (200, {"escalation_policy": {"num_loops": 2, "escalation_rules": [
        {"escalation_delay_in_minutes": 30, "targets": [{"type": "user_reference", "summary": "Ada Lovelace"}]},
        {"escalation_delay_in_minutes": 60, "targets": [{"type": "schedule_reference", "summary": "Managers"}]}]}})
    use_fake(routes)
    policy = server.get_oncall("Payments")["escalation_policy"]
    assert policy["repeats_if_unanswered"] == 2
    assert policy["levels"][0] == {"level": 1, "minutes_before_next_level": 30, "pages": [{"type": "user", "name": "Ada Lovelace"}]}
    assert policy["levels"][1]["pages"] == [{"type": "schedule", "name": "Managers"}]  # a step can page a person OR a rota


def test_oncall_still_works_if_policy_details_fail(use_fake):
    # The plan details are blocked (403), but we should still say who is on call.
    routes = oncall_routes([{"user": {"id": "PUSR001", "summary": "Ada Lovelace"}, "escalation_level": 1}])
    routes["/escalation_policies/PEP0001"] = (403, {})
    use_fake(routes)
    result = server.get_oncall("Payments")
    assert result["on_call"][0]["first_name"] == "Ada"      # the main answer is still there
    assert "levels_error" in result["escalation_policy"]    # and the missing part is reported, not hidden


def test_oncall_asks_only_for_current_shift(use_fake):
    # Check WHAT we asked PagerDuty: only people on call right now, for the right escalation policy.
    seen = use_fake(oncall_routes([{"user": {"id": "PUSR001", "summary": "Ada"}, "escalation_level": 1}]))
    server.get_oncall("Payments")
    oncall_request = next(r for r in seen if r.url.path == "/oncalls")
    assert oncall_request.url.params["earliest"] == "true"
    assert oncall_request.url.params["escalation_policy_ids[]"] == "PEP0001"


def test_nobody_on_call_is_not_an_error(use_fake):
    use_fake(oncall_routes([]))  # PagerDuty says: nobody is on call
    result = server.get_oncall("Payments")
    assert "error" not in result                       # the lookup worked...
    assert result["on_call"] == []                     # ...there is just nobody there
    assert "Nobody is on call" in result["summary"]    # and we say so in words


def test_ambiguous_service_lists_choices_instead_of_guessing(use_fake):
    # "Payments" could mean two services. We must list them and NOT pick one.
    other = {**SERVICE, "id": "PSVC002", "name": "Payments Sandbox"}
    use_fake({"/services": (200, {"services": [SERVICE | {"name": "Payments EU"}, other], "more": False})})
    result = server.get_oncall("Payments")
    assert "matches several services" in result["error"]
    assert "Payments Sandbox" in result["error"]


def test_exact_name_wins_when_it_is_also_a_prefix_of_others(use_fake):
    # "payments" exactly matches one service, even though another name starts with it. Pick the exact one.
    other = {**SERVICE, "id": "PSVC002", "name": "Payments Sandbox"}
    use_fake({**oncall_routes([]), "/services": (200, {"services": [other, SERVICE], "more": False})})
    assert server.get_oncall("payments")["service"]["id"] == "PSVC001"


def test_unknown_service_gives_helpful_error(use_fake):
    use_fake({"/services": (200, {"services": [], "more": False})})  # no service has that name
    assert "find_services" in server.get_oncall("Nope")["error"]


# ====================================================== list_open_incidents ==
# These tests check the "open incidents" tool.

# A made-up incident we reuse in several tests.
INCIDENT = {"id": "PINC001", "incident_number": 7, "title": "DB down", "status": "triggered", "urgency": "high",
            "service": {"summary": "Payments"}, "created_at": "2026-01-01T00:00:00Z",
            "assignments": [{"assignee": {"summary": "Ada Lovelace"}}], "acknowledgements": []}


def test_open_incidents_asks_for_open_statuses_and_all_dates(use_fake):
    seen = use_fake({"/incidents": (200, {"incidents": [INCIDENT], "more": False})})
    result = server.list_open_incidents()
    params = seen[0].url.params  # what we actually asked PagerDuty
    assert params.get_list("statuses[]") == ["triggered", "acknowledged"]
    assert params["date_range"] == "all"   # otherwise old open incidents would be missed without warning
    assert result["incidents"][0]["assigned_to"] == ["Ada Lovelace"]
    assert "1 not yet acknowledged" in result["summary"]


def test_no_open_incidents_is_a_normal_answer(use_fake):
    use_fake({"/incidents": (200, {"incidents": [], "more": False})})
    result = server.list_open_incidents()
    assert result["count"] == 0 and "No open incidents" in result["summary"]


def test_bad_urgency_is_rejected_with_a_hint(use_fake):
    use_fake({})
    assert "'high' or 'low'" in server.list_open_incidents(urgency="medium")["error"]


def test_limit_is_clamped_and_truncation_is_reported(use_fake):
    # We ask for 5000, which is too many. It should be reduced to 100, and we should be told there is more.
    seen = use_fake({"/incidents": (200, {"incidents": [INCIDENT] * 100, "more": True})})
    result = server.list_open_incidents(limit=5000)
    assert seen[0].url.params["limit"] == "100"   # reduced to the most PagerDuty allows
    assert result["truncated"] is True and "narrow" in result["summary"]


def test_service_filter_uses_the_resolved_id(use_fake):
    seen = use_fake({"/services": (200, {"services": [SERVICE], "more": False}),
                     "/incidents": (200, {"incidents": [], "more": False})})
    server.list_open_incidents(service="Payments", urgency="HIGH")
    incident_request = next(r for r in seen if r.url.path == "/incidents")
    assert incident_request.url.params["service_ids[]"] == "PSVC001"   # the name became the real ID
    assert incident_request.url.params["urgencies[]"] == "high"        # "HIGH" was turned into "high"


# ===================================================== get_incident_context ==
# These tests check the "everything about one incident" tool.
def context_routes(**overrides):
    """Fake answers for one incident, plus its notes, alerts, timeline and changes.

    `overrides` lets a test replace one answer, for example to make alerts fail.
    """
    routes = {
        "/incidents/PINC001": (200, {"incident": {**INCIDENT, "description": "DB is down",
                                                  "escalation_policy": {"summary": "Payments EP"}}}),
        "/incidents/PINC001/notes": (200, {"notes": [{"user": {"summary": "Ada"}, "created_at": "t1", "content": "Looking"}]}),
        "/incidents/PINC001/alerts": (200, {"alerts": [{"id": "A1", "status": "triggered", "severity": "critical", "summary": "CPU"}], "more": False}),
        "/incidents/PINC001/log_entries": (200, {"log_entries": [{"created_at": "t2", "summary": "Triggered"}], "more": False}),
        "/incidents/PINC001/related_change_events": (200, {"change_events": [{"timestamp": "t0", "summary": "Deploy v2", "source": "ci"}]}),
    }
    return {**routes, **overrides}


def test_context_bundles_everything_an_engineer_needs(use_fake):
    use_fake(context_routes())
    result = server.get_incident_context("PINC001")
    assert result["incident"]["title"] == "DB down"
    assert result["notes"]["items"][0]["text"] == "Looking"
    assert result["alerts"]["items"][0]["severity"] == "critical"
    assert result["timeline_newest_first"]["items"][0]["what"] == "Triggered"
    assert result["recent_changes"]["items"][0]["what"] == "Deploy v2"


def test_one_failing_section_does_not_lose_the_rest(use_fake):
    # Make only the alerts fail (403 = not allowed). Everything else should still come back.
    use_fake(context_routes(**{"/incidents/PINC001/alerts": (403, {})}))
    result = server.get_incident_context("PINC001")
    assert "error" in result["alerts"]                       # that one part says it failed
    assert result["notes"]["items"][0]["text"] == "Looking"  # the other parts are still there


def test_unknown_incident_returns_error(use_fake):
    use_fake({})  # nothing exists in the fake, so every lookup gives 404
    assert "Not found" in server.get_incident_context("PNOPE00")["error"]


def test_blank_incident_id_is_refused(use_fake):
    use_fake({})
    assert "required" in server.get_incident_context("  ")["error"]
