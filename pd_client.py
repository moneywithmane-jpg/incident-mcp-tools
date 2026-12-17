"""
pd_client.py - the "helper" file that talks to PagerDuty for us.

Think of it like a waiter in a restaurant:
  - The tools in server.py are the customers. They just say what they want
    ("who is on call?").
  - This file is the waiter. It goes to the kitchen (PagerDuty), deals with all
    the messy stuff, and brings back the food.

Why keep it in its own file?
  So server.py stays short and easy to read, and all the messy parts live in one
  place. That also makes them easy to test.

The messy parts this file handles:
  1. Login         - the secret password (token) comes from outside the code, so it
                     never gets saved in a file by accident.
  2. Slow down!    - if PagerDuty says "you are asking too fast", we wait a bit
                     and try again.
  3. Pages         - PagerDuty sends long lists in chunks (pages), like pages in a
                     book. We turn the pages for you, but we stop at a limit.
  4. Errors        - when something goes wrong, we write a short sentence that
                     says what happened and what to try next.
"""

import os
import time

import httpx

# The web address of PagerDuty's API (the place our code sends questions to).
BASE_URL = "https://api.pagerduty.com"

# --- Limits. They are all at the top so they are easy to find and change. ---
PAGE_SIZE = 100        # PagerDuty gives us at most 100 items at a time.
MAX_RETRIES = 3        # If a request fails for a temporary reason, try again up to 3 times.
MAX_WAIT_SECONDS = 30  # Never wait longer than 30 seconds, even if told to.


class PagerDutyError(Exception):
    """Our own kind of error, with a message a person (or an AI) can understand.

    A normal web error just says "404 Not Found", which does not help much.
    Ours says what went wrong AND what to try next.
    """


def make_client(token: str | None = None, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """Set up the connection to PagerDuty (like opening the phone line).

    The `transport` part is only for the tests. It lets a test plug in a FAKE
    PagerDuty, so the tests never use the real internet.
    """
    # Use the token we were given, or look for it in the computer's settings.
    token = token or os.environ.get("PAGERDUTY_API_TOKEN")
    if not token:
        # Stop right away with a clear message. Otherwise we would get a
        # confusing "401 error" much later and not know why.
        raise PagerDutyError(
            "PAGERDUTY_API_TOKEN is not set. Set it in the environment of the server "
            "(for example in the MCP client config) and restart."
        )
    return httpx.Client(
        base_url=BASE_URL,
        headers={
            # This is how we prove to PagerDuty who we are (like showing an ID card).
            "Authorization": f"Token token={token}",
            # PagerDuty has more than one version of its API. We say which one we want.
            "Accept": "application/vnd.pagerduty+json;version=2",
        },
        timeout=20.0,  # give up after 20 seconds, so we never wait forever
        transport=transport,
    )


def get(client: httpx.Client, path: str, params: dict | None = None, _sleep=time.sleep) -> dict:
    """Ask PagerDuty ONE question and return the answer.

    If it fails for a temporary reason, we wait a little and try again.
    (`_sleep` is a parameter only so tests can skip the waiting and run fast.)
    """
    # "attempt" counts our tries: 0 is the first try, then 1, 2, 3 for retries.
    for attempt in range(MAX_RETRIES + 1):
        try:
            resp = client.get(path, params=params)
        except httpx.HTTPError as exc:
            # The request never reached PagerDuty (no internet, or it was too slow).
            if attempt < MAX_RETRIES:
                _sleep(min(2**attempt, MAX_WAIT_SECONDS))  # wait 1s, then 2s, then 4s
                continue  # go back to the top and try again
            raise PagerDutyError(f"Could not reach PagerDuty ({type(exc).__name__}). Try again shortly.") from exc

        # ---- Rate limit: PagerDuty says "you are asking too fast, slow down" ----
        if resp.status_code == 429:
            if attempt < MAX_RETRIES:
                # PagerDuty tells us how many seconds to wait. We listen to it.
                wait = _seconds(resp.headers.get("ratelimit-reset"), default=2**attempt)
                _sleep(min(max(wait, 1), MAX_WAIT_SECONDS))
                continue
            raise PagerDutyError("PagerDuty is rate-limiting us (too many requests). Wait a minute and try again.")

        # ---- PagerDuty itself had a hiccup (errors starting with 5). Wait longer each time. ----
        if resp.status_code >= 500 and attempt < MAX_RETRIES:
            _sleep(min(2**attempt, MAX_WAIT_SECONDS))
            continue

        # Everything else: either it worked (200) or it is an error we explain below.
        return _check(resp, path)

    # We should never get here, but if we do, say something sensible.
    raise PagerDutyError("PagerDuty did not answer after several tries.")


def _seconds(text, default: float) -> float:
    """Turn the "wait this long" header into a number. If it is missing or odd, use the default.

    Before, a strange value (like "abc") would crash us right when PagerDuty was busy.
    """
    try:
        return float(text)
    except (TypeError, ValueError):
        return float(default)


def _check(resp: httpx.Response, path: str) -> dict:
    """Look at the answer. If it worked, return the data. If not, explain the problem simply."""
    if resp.status_code == 200:  # 200 means "all good"
        return resp.json()
    if resp.status_code == 401:  # 401 means "who are you? your password is wrong"
        return _raise("The PagerDuty token was rejected (401). Check PAGERDUTY_API_TOKEN.")
    if resp.status_code == 403:  # 403 means "we know who you are, but you are not allowed"
        return _raise("This token is not allowed to read that (403). A token with more access is needed.")
    if resp.status_code == 404:  # 404 means "that thing does not exist"
        # This message is kept general on purpose. This helper is used for services,
        # incidents and people, so it must not give advice that only fits one of them.
        return _raise(f"Not found (404) for {path}. Check that the ID is correct.")
    return _raise(f"PagerDuty returned an unexpected error ({resp.status_code}) for {path}.")


def _raise(message: str):
    """A tiny shortcut that stops the program with our own kind of error."""
    raise PagerDutyError(message)


def paginate(client: httpx.Client, path: str, key: str, params: dict | None = None, max_items: int = 100):
    """Get a long list from PagerDuty, one page at a time, but never more than `max_items`.

    Like reading a book: PagerDuty hands us one page, we ask for the next page,
    and so on, until the book ends or we have enough.

    It gives back two things: (items, truncated)
      items     - the list we collected
      truncated - True if PagerDuty had MORE than we handed back

    Why `truncated` matters: if we cut a list short and say nothing, the AI would
    believe it has the WHOLE list and could give a confident but wrong answer.
    So we always tell it when the list was cut short.

    How PagerDuty pages work: we ask for "100 items starting at number 0", then
    "100 items starting at number 100"... Each answer includes `"more": true`
    while another page is waiting.
    """
    params = dict(params or {})   # make a copy so we never change the caller's list of settings
    items: list = []              # where we collect everything we get
    seen_ids: set = set()         # IDs we already have (see the note below about repeats)
    offset = 0                    # "start counting from here" (0 = the very first item)
    while True:
        # Ask for the next page: how many to get (limit) and where to start (offset).
        page_params = {**params, "limit": min(PAGE_SIZE, max_items), "offset": offset}
        data = get(client, path, page_params)
        batch = data.get(key, [])  # the items on this page
        # Offset paging has a catch: if something is added or removed while we are
        # turning pages, an item can show up twice. So we skip any ID we already have.
        added = 0
        for item in batch:
            ident = item.get("id") if isinstance(item, dict) else None
            if ident is not None:
                if ident in seen_ids:
                    continue
                seen_ids.add(ident)
            items.append(item)
            added += 1
        if batch and added == 0:
            # A whole page of things we already have means something odd is going on.
            # Stop here instead of looping forever, and say the list may be incomplete.
            return items[:max_items], True

        if len(items) >= max_items:
            # We have as many as we want. Did PagerDuty still have more waiting?
            truncated = len(items) > max_items or bool(data.get("more"))
            return items[:max_items], truncated
        if not data.get("more") or not batch:
            return items, False  # no more pages, so we really did get everything
        offset += len(batch)     # move the start point forward to the next page
