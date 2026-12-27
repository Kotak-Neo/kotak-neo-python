"""Diagnostic: probe the Trade API's new per-hour hit limit on
totp_login()/totp_validate() the backend team mentioned -- per their
description, each of these two endpoints independently allows at most
MAX_HITS_PER_HOUR (5, per their description) calls per account within an
hour; calls beyond that are expected to be rejected. This script doesn't
presuppose the exact rejection shape (status code, body, and/or
Retry-After/X-RateLimit-* headers) -- it records what the real backend
actually returns for every attempt, so the exact attempt number the limit
first kicks in on (and the exact error shape) can be read directly off
this run's output, the same way ws_connection_limit_test.py does for the
SFeed WebSocket connection limit.

This script makes NUM_ATTEMPTS (7, two past the stated 5/hour limit)
sequential calls to EACH endpoint in turn:
  1. A run of totp_login() attempts, each with a freshly-generated TOTP
     code (pyotp.TOTP(secret).now(), called fresh per attempt).
  2. Using whichever login attempt above last succeeded (the SDK only
     overwrites configuration.sid/view_token on a 2xx response that
     carries a "data" body -- see TotpAPI.totp_login -- so a later
     rate-limited attempt can't clobber an earlier successful session),
     a run of totp_validate() attempts against that one session, same
     mpin each time.

Neither TotpAPI.totp_login() nor TotpAPI.totp_validate() expose the raw
Urllib3Response -- they return only the parsed JSON body -- so this script
wraps the shared RestClient.request() (see _wrap_rest_client()) to
capture the actual status code, elapsed time, and any
rate_limit_headers()-recognized response headers for every call it makes,
the same "wrap an internal method to see what the public API doesn't
expose" approach ws_connection_limit_test.py uses for the WebSocket auth
frame/disconnect signals.

Whether a *successful* totp_validate() can be repeated against the same
sid/view_token at all (independent of the new rate limit) isn't
documented -- this script doesn't assume either way; it just reports
whatever the backend actually does with each attempt.

Burns real attempts against your account's actual hourly quota on BOTH
endpoints -- do not run this more than once an hour, and expect it to
leave your account's login/validate quota exhausted for the rest of that
hour. Not a pytest test (no .env/live backend in CI) -- run directly,
same convention as smoke_test.py/ws_connection_limit_test.py:

    python tests/e2e/trade_api_rate_limit_test.py
"""

import contextlib
import json
import sys
import time

import pyotp
from decouple import config

from neo_api_client import NeoAPI
from neo_api_client.logger import setup_logging
from neo_api_client.rest import rate_limit_headers

setup_logging(level="NOLOG", file_level="INFO")

# Force line-buffered stdout regardless of how this script is invoked --
# same reasoning as ws_connection_limit_test.py.
with contextlib.suppress(AttributeError, ValueError):
    sys.stdout.reconfigure(line_buffering=True)

NUM_ATTEMPTS = 7
ATTEMPT_INTERVAL_SECONDS = 3
# Extra pause after the 6th attempt specifically -- the first attempt past
# the backend's stated 5/hour limit -- rather than the usual
# ATTEMPT_INTERVAL_SECONDS gap, before firing the 7th.
SLEEP_AFTER_SIXTH_ATTEMPT_SECONDS = 70

# Substrings checked case-insensitively against the response body/reason
# when the status code alone isn't a clean 429 -- a backend-level hit
# limit might come back as a 200 with an error payload instead (same
# pattern totp_login()/totp_validate() already use for other errors, see
# TotpAPI). Purely a heuristic for this script's own summary table --
# doesn't affect what gets printed for each attempt, every attempt's full
# raw response is always shown.
_LIMIT_HINT_SUBSTRINGS = ("too many", "rate limit", "limit exceeded", "hourly limit")


def _env_credentials():
    """Same .env keys as smoke_test.py/ws_connection_limit_test.py."""
    consumer_key = config("NEO_CONSUMER_KEY", default=None)
    environment = config("NEO_ENVIRONMENT", default="uat")

    try:
        mobile_number = config("NEO_MOBILE_NUMBER")
        ucc = config("NEO_UCC")
        mpin = config("NEO_MPIN")
    except Exception as e:
        print("\n" + "=" * 80)
        print("ERROR: Missing required environment variables in .env file")
        print("=" * 80)
        print(f"\n{e}")
        print("\nPlease ensure .env file exists with the following variables:")
        print("  - NEO_MOBILE_NUMBER")
        print("  - NEO_UCC")
        print("  - NEO_MPIN")
        print("\nSee .env.example for template")
        print("=" * 80)
        raise SystemExit(1) from e

    totp_secret = config("NEO_TOTP_SECRET", default=None)

    return {
        "consumer_key": consumer_key,
        "environment": environment,
        "mobile_number": mobile_number,
        "ucc": ucc,
        "mpin": mpin,
        "totp_secret": totp_secret,
    }


def _fresh_totp(totp_secret, attempt_index):
    """A freshly-generated TOTP code for this attempt -- auto-generated
    from NEO_TOTP_SECRET when set, otherwise prompted manually (expect to
    be prompted NUM_ATTEMPTS separate times if so)."""
    if totp_secret:
        code = pyotp.TOTP(totp_secret).now()
        print(f"[AUTO-GENERATED TOTP for attempt #{attempt_index}]: {code}")
        return code
    code = input(
        f"\nNEO_TOTP_SECRET not set -- enter TOTP code for attempt #{attempt_index}: "
    ).strip()
    print(f"[MANUAL TOTP for attempt #{attempt_index}]: {code}")
    return code


def _wrap_rest_client(rest_client):
    """Wrap rest_client.request so every call this script makes records
    its raw Urllib3Response (status_code, rate_limit_headers(), elapsed
    time) into the returned dict -- TotpAPI.totp_login()/totp_validate()
    only return the parsed JSON body, not the raw Urllib3Response, so this
    is the only way to see the actual HTTP status code and any
    Retry-After/X-RateLimit-* headers the backend sends back on a
    rate-limited hit.

    Single-threaded/sequential caller (this script never calls totp_login
    or totp_validate concurrently), so overwriting the same dict on every
    call -- rather than appending to a list -- is safe: by the time a
    caller reads it, the one call it made has already returned.
    """
    original_request = rest_client.request
    captured = {}

    def request_and_capture(*args, **kwargs):
        start = time.perf_counter()
        response = original_request(*args, **kwargs)
        captured["status_code"] = response.status_code
        captured["headers"] = rate_limit_headers(response)
        captured["elapsed_ms"] = round((time.perf_counter() - start) * 1000, 2)
        return response

    rest_client.request = request_and_capture
    return captured


def _looks_rate_limited(status_code, body):
    if status_code == 429:
        return True
    text = json.dumps(body, default=str).lower() if body is not None else ""
    return any(hint in text for hint in _LIMIT_HINT_SUBSTRINGS)


def _record_attempt(label, attempt_index, captured, body):
    status_code = captured.get("status_code")
    headers = captured.get("headers", {})
    elapsed_ms = captured.get("elapsed_ms")
    limited = _looks_rate_limited(status_code, body)

    print(f"\n{'=' * 80}")
    print(f"{label} -- attempt #{attempt_index}/{NUM_ATTEMPTS}")
    print("=" * 80)
    print(f"status_code={status_code} elapsed_ms={elapsed_ms}")
    if headers:
        print(f"rate-limit headers: {headers}")
    print("response body:")
    print(json.dumps(body, indent=2, default=str))
    if limited:
        print(
            f"\n{'*' * 80}\n"
            f"*** [{label} #{attempt_index}] LOOKS RATE-LIMITED at {time.strftime('%H:%M:%S')} -- "
            f"status_code={status_code}\n"
            f"{'*' * 80}"
        )

    return {
        "attempt": attempt_index,
        "status_code": status_code,
        "elapsed_ms": elapsed_ms,
        "headers": headers,
        "body": body,
        "limited": limited,
    }


def _sleep_between_attempts(attempt_index, total):
    """The usual ATTEMPT_INTERVAL_SECONDS gap between attempts, except
    after the 6th one specifically -- a longer SLEEP_AFTER_SIXTH_ATTEMPT_SECONDS
    pause -- and no sleep at all after the final attempt."""
    if attempt_index >= total:
        return
    if attempt_index == 6:
        print(
            f"\n[PAUSE] Sleeping {SLEEP_AFTER_SIXTH_ATTEMPT_SECONDS}s after attempt #6 "
            "before continuing..."
        )
        time.sleep(SLEEP_AFTER_SIXTH_ATTEMPT_SECONDS)
    else:
        time.sleep(ATTEMPT_INTERVAL_SECONDS)


def _probe_login(client, creds, captured, attempt_index):
    totp_code = _fresh_totp(creds["totp_secret"], attempt_index)
    body = client.totp_login(mobile_number=creds["mobile_number"], ucc=creds["ucc"], totp=totp_code)
    return _record_attempt("TOTP LOGIN", attempt_index, captured, body)


def _probe_validate(client, creds, captured, attempt_index):
    body = client.totp_validate(mpin=creds["mpin"])
    return _record_attempt("TOTP VALIDATE", attempt_index, captured, body)


def _print_summary(label, results):
    print("\n" + "=" * 100)
    print(f"{label} RATE LIMIT CHECK ({len(results)} sequential attempts)")
    print("=" * 100)
    header = f"{'#':<4}{'Status':<8}{'Latency(ms)':<13}{'Limited?':<10}Rate-limit headers"
    print(header)
    for r in results:
        print(
            f"{r['attempt']:<4}{str(r['status_code']):<8}{str(r['elapsed_ms']):<13}"
            f"{str(r['limited']):<10}{r['headers'] or ''}"
        )

    limited_results = [r for r in results if r["limited"]]
    print("-" * 100)
    print(f"Attempts that looked rate-limited: {len(limited_results)}/{len(results)}")
    if limited_results:
        first_limited = limited_results[0]["attempt"]
        print(f"First rate-limited attempt number: {first_limited}")
        print(
            "\n[NOTE] One or more attempts were rejected in a way consistent with "
            "the backend's new 5-hits-per-hour limit on this endpoint -- see the "
            "'response body'/'rate-limit headers' printed above for each attempt "
            "for the exact shape the backend uses."
        )
    else:
        print(
            f"\n[NOTE] All {len(results)} attempts went through with no sign of a "
            "rate limit at this count -- either the limit wasn't reached (e.g. "
            "this account already had attempts counted against it earlier this "
            "hour, from a previous run or normal usage) or it doesn't surface in "
            "a way this script's heuristics recognize (see the raw response "
            "bodies printed above)."
        )


def main():
    creds = _env_credentials()
    client = NeoAPI(
        consumer_key=creds["consumer_key"],
        environment=creds["environment"],
        access_token=None,
        neo_fin_key=None,
    )
    captured = _wrap_rest_client(client.api_client.rest_client)

    print("\n" + "#" * 100)
    print("PHASE 1: TOTP LOGIN rate limit probe")
    print("#" * 100)
    login_results = []
    for i in range(1, NUM_ATTEMPTS + 1):
        login_results.append(_probe_login(client, creds, captured, i))
        _sleep_between_attempts(i, NUM_ATTEMPTS)
    _print_summary("TOTP LOGIN", login_results)

    if not client.api_client.configuration.sid:
        print(
            "\n[ABORT] No login attempt produced a usable session (sid) -- cannot "
            "probe totp_validate() without one. See the login attempts' response "
            "bodies above for why every attempt failed."
        )
        return

    print("\n" + "#" * 100)
    print("PHASE 2: TOTP VALIDATE rate limit probe")
    print("#" * 100)
    print(
        "Using the last successful login's session (sid="
        f"{client.api_client.configuration.sid}) for every attempt below.\n"
    )
    validate_results = []
    for i in range(1, NUM_ATTEMPTS + 1):
        validate_results.append(_probe_validate(client, creds, captured, i))
        _sleep_between_attempts(i, NUM_ATTEMPTS)
    _print_summary("TOTP VALIDATE", validate_results)

    with contextlib.suppress(Exception):
        client.logout()


if __name__ == "__main__":
    main()
