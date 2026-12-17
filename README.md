# PagerDuty MCP tools: on-call and incidents

A small [MCP](https://modelcontextprotocol.io) server that lets an LLM answer questions like:

- "Who's on call for Payments right now?"
- "Are there any open high-urgency incidents, and has anyone acknowledged them?"
- "Give me what I need to start investigating incident X."

```
LLM client  --MCP (stdio)-->  server.py  --HTTPS-->  PagerDuty REST API
```

The model never talks to PagerDuty directly. It reads each tool's description, picks a tool, and gets back a short, tidy answer.

## Tools (all read-only)

| Tool | Input | Returns |
|---|---|---|
| `find_services` | optional name search | service IDs, names and escalation policies |
| `get_oncall` | service name or ID, optional `at_time` | who is on call now (or at `at_time`, UTC), by escalation level, with first/last name, email, phone, SMS (only methods that are switched on), each person's own notification rules by urgency, plus the escalation policy (who is paged at each level, and after how many minutes it moves on) |
| `get_escalation_policy` | service name or ID | who is paged at each level, how many minutes before the next level, how many times the chain repeats |
| `find_person` | part of a name or an email | up to 10 people with first/last name, email, role, time zone, teams, phone and SMS numbers (only those switched on), switched-off methods, and their notification rules (how and when they want to be reached, by high and low urgency) |
| `list_open_incidents` | optional `service`, `urgency`, `limit` | open (triggered/acknowledged) incidents, who they are assigned to, who acknowledged them |
| `get_incident_context` | incident ID | the incident, notes, alerts, a timeline (newest first) and recent related changes |

## Setup

Developed and tested on Python 3.14 with `mcp` 2.3 and `httpx` 0.29 (see `requirements.txt`).

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export PAGERDUTY_API_TOKEN=<token>      # never commit this; it is only read from the environment
```

## Run the tests (no network, no token needed)

```bash
pytest
```

The tests use a fake PagerDuty, so they cover rate limits, server errors, paging, empty schedules and ambiguous names without touching the internet.

## Try it without an LLM

```bash
python demo.py
```

This starts the server as a subprocess, connects over MCP, lists the tools (what a model sees) and calls them in the order a model would. It is a scripted tool-call sequence, so the sequence is fixed here, while a real model would choose the calls itself.

## Connect it to an LLM

The server speaks MCP over stdio, so any MCP client can launch it.

**Claude Code**
```bash
claude mcp add pagerduty -e PAGERDUTY_API_TOKEN=<token> -- /full/path/to/.venv/bin/python /full/path/to/server.py
```

**Claude Desktop / Cursor** (JSON config)
```json
{
  "mcpServers": {
    "pagerduty": {
      "command": "/full/path/to/.venv/bin/python",
      "args": ["/full/path/to/server.py"],
      "env": { "PAGERDUTY_API_TOKEN": "<token>" }
    }
  }
}
```

Then ask: "Who's on call for Widget Pro Beta?" or "Any open high-urgency incidents?"

Checked with Claude Code as the client: given a plain question and only these tools, the model chose `list_open_incidents` and `get_oncall` by itself and answered correctly (an open high-urgency incident on Widget Pro Beta, unacknowledged, with the two people on call).

## Evals (does a real model use the tools correctly?)

The unit tests check the code. `evals/` checks the model: given a plain question, does it pick the right tool, and does it behave sensibly when it should not act?

```bash
PAGERDUTY_API_TOKEN=<token> python evals/run_evals.py     # needs the `claude` CLI; uses a little usage
```

`evals/cases.json` has 12 questions, each with the expected tool: on-call by name, on-call at a future time, open incidents (all, and for one service), incident by ID, listing services, a person's phone number, how a person wants to be notified (and that their SMS is switched off), the escalation plan, an unclear name (must not guess), an unknown service (must fail clearly) and a write request (must refuse, since the tools are read-only). Latest run: 12/12 passed with Claude Code as the client. The first version of this eval found a real problem: for an unclear service name the model called `get_oncall` 8 times in a row. After the tool descriptions said "ask the user, don't guess", it needed 1 call. Limits: only 12 cases, one model, tool names and answer contents are checked but not parameters, and the account is a practice account with little data.

## Design decisions and tradeoffs

- **Read-only.** None of the tools change anything. An agent that can act (add a note, reassign, escalate) needs a human approval step first. I left that out on purpose.
- **Small, shaped answers instead of raw API output.** Each tool returns only the fields an engineer needs. This keeps answers cheap and cuts down on the model latching onto irrelevant fields.
- **Names or IDs.** People say "Payments", PagerDuty needs an ID. `get_oncall` and `list_open_incidents` accept either. If a name matches several services, the tool **lists them and refuses to guess**, because paging the wrong team is worse than asking.
- **Never mistake a partial list for a full one.** Lists are capped and say `truncated: true` with a note when more exist.
- **Empty is not an error.** "Nobody is on call" and "no open incidents" are normal answers with a plain sentence. Real errors come back as `{"error": "..."}` with a hint for what to try next, not as a stack trace.
- **One failing section doesn't sink the answer.** In `get_incident_context`, if (say) alerts fail with 403, notes, timeline and changes are still returned.
- **Retries.** HTTP 429 is retried using PagerDuty's `ratelimit-reset` header, and 5xx and network errors are retried with exponential backoff (max 3 retries, waits capped at 30 s).
- **Pagination.** Offset paging, 100 per request, with a per-tool cap on total items. Offset paging can repeat an item if data changes between pages, so repeated IDs are skipped, and a page that adds nothing new stops the loop instead of spinning forever.
- **A diary of tool calls.** Every call writes one line to stderr (tool, inputs, seconds, ok or error). The token is never an input, so it never appears.
- **Remember people for a minute.** Contact details are cached for 60 seconds, so repeated on-call questions do not repeat the per-person requests.

## Assumptions and known limits

- `list_open_incidents` uses `date_range=all`. PagerDuty only searches the last month by default, which would silently hide an older incident that is still open (the practice account has one).
- "On call now" means `earliest=true` entries for the service's escalation policy. Schedule overrides are whatever PagerDuty already reports in that call. I didn't add extra override logic.
- When several people are on call at the same level, all are listed. I don't try to decide who PagerDuty would page first.
- Service lookup by name uses PagerDuty's `query` search, limited to 25 candidates.
- Contact methods are fetched with one call per distinct person (no batch endpoint was used), cached in memory for 60 seconds. Fine for a handful of people. At larger scale this would need a shared cache or batching, and the 60 seconds means a just-changed phone number can be stale for up to a minute.
- `at_time` asks PagerDuty for exactly that moment (since = until). The practice account has no schedules (everyone is always on call), so schedule-based answers for a future time are covered by tests with fake data only, not by real data.
- **Contact preferences** come from PagerDuty's notification rules, fetched in the same request as the contact methods (`include[]=contact_methods&include[]=notification_rules`). A switched-off contact method is not offered as a way to reach someone; it is listed separately, and a rule that uses it is marked `working: false`. This was found on the practice account, where one person's SMS is switched off. Not covered: per-schedule overrides of notification behaviour, and whether the person has actually verified a phone number.
- All times are UTC. A time without a time zone is treated as UTC.
- The practice account has no incidents with alerts, so the alerts section is covered by tests with fake data only, not by real data.
- Tested against the practice account, with a fake PagerDuty in the tests, and with Claude Code as the client. Not tested against a large real account or with other models.

## What I would change before letting an agent use this on a real customer's account

1. **Credentials per customer.** One token per customer, stored in a secrets manager, never in a shared process-wide variable. The server must never mix customers.
2. **Least privilege.** A read-only API token for these tools, and separate, narrower credentials for any future write tool.
3. **Human approval for anything that acts.** Read-only by default, an explicit allow-list for write tools, and a confirmation step with an audit trail of who approved what.
4. **Rate limiting per customer.** A per-customer budget so one busy customer can't use up the shared allowance, plus caching of short-lived answers (services, contact methods).
5. **Observability.** The tools already write a one-line diary per call. Production would need structured logs shipped somewhere, metrics on errors and 429s, and tracing from the model's request to the API call.
6. **Network exposure.** Keep stdio for local use. If it is ever served over HTTP, put authentication in front of it, since a shared key would otherwise be usable by anyone who can reach it.
7. **Async and timeouts at volume.** The client is synchronous, which is fine for one user. Many concurrent calls would need an async client, connection reuse and tighter timeouts.
8. **Evaluate with real models.** Run a set of real questions through a model and check it chooses the right tool, and watch for tool-misuse patterns.

## How I used AI

I used Claude Code as my coding assistant. I set the direction: the focus areas (users and contact methods; services, escalation policies and on-calls; incidents, alerts and notes), a working connection to a real LLM, plain-language comments, and later extra tools, an eval, a gap review and contact preferences. The assistant drafted the code, the tests, the eval and this README. The design choices and the reasons for them are in "Design decisions and tradeoffs" above.

How it was checked:
- Real PagerDuty responses (services, on-calls, users, incidents, notes, alerts, timeline, notification rules) were inspected first, and the tools were shaped around them.
- The 46 tests use a fake PagerDuty. Several were checked by deliberately breaking the code (for example the `date_range=all` setting, the time parameters, repeat-skipping, and the rule that switched-off contact methods are not offered) and confirming a test failed.
- Against the practice account this found real traps: PagerDuty only searches the last month by default, so an older open incident was missed until `date_range=all` was added; and one person's SMS number is switched off, so it must not be offered as a way to reach them.
- The eval (`evals/`) runs 12 plain questions through a real model (Claude Code as the client). It found that the model called `get_oncall` 8 times for an unclear name; after the tool description was changed it needed 1 call. Latest run: 12/12.
