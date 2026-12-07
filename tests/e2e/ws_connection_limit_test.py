"""Diagnostic: probe the SFeed WebSocket connection limit the backend team
mentioned -- per their description, only MAX_SERVER_CONNECTIONS (a
server-side, configurable value -- 2 in their example) connections for a
single user are allowed to stay up at once; as soon as a connection beyond
that limit is established, the *oldest* still-open connection gets
disconnected by the server.

This script opens NUM_CONNECTIONS independent WebSocket connections for
the SAME authenticated session (each its own TCP socket), staggered
CONNECT_STAGGER_SECONDS apart so their open order is unambiguous -- all of
them are meant to be persistent (nothing in this script closes one early);
each is expected to stay open indefinitely from the client's side, so any
connection that goes down before the final close-everything step at the
end was dropped by the *server*, which is exactly the behavior this script
is trying to catch and log the instant it happens (see
_trace_ws_disconnect()).

Not a pytest test (no `.env`/live backend in CI) -- run directly, same
convention as smoke_test.py:

    python tests/e2e/ws_connection_limit_test.py
"""

import asyncio
import contextlib
import json
import sys
import time

import pyotp
from decouple import config

from neo_api_client import NeoAPI
from neo_api_client.logger import setup_logging

setup_logging(level="NOLOG", file_level="INFO")

# Force line-buffered stdout regardless of how this script is invoked --
# interactively it already is, but piped through `tee`/redirected to a file
# (common for a run this long) Python defaults to full block buffering, which
# would hold every print() -- including a disconnect alert -- in memory for
# minutes instead of showing it on screen the instant it's printed.
with contextlib.suppress(AttributeError, ValueError):
    sys.stdout.reconfigure(line_buffering=True)

NUM_CONNECTIONS = 10
CONNECT_STAGGER_SECONDS = 30
LISTEN_SECONDS = 60
MONITOR_INTERVAL_SECONDS = 5


async def _collect_for(ws, seconds, on_message=None):
    """Read messages from `ws` for a fixed window, then stop.

    Same helper as smoke_test.py's _collect_for() -- duplicated rather than
    imported since smoke_test.py is a standalone script (importing it would
    re-run its own module-level login/test flow).
    """
    count = 0
    loop = asyncio.get_event_loop()
    deadline = loop.time() + seconds
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        try:
            message = await asyncio.wait_for(ws.__anext__(), timeout=remaining)
        except (asyncio.TimeoutError, StopAsyncIteration):
            break
        count += 1
        if on_message:
            on_message(message)
    return count


def _trace_ws_frames(ws):
    """Wrap the live socket's send() so every outgoing WS frame is printed.

    Same helper as smoke_test.py's _trace_ws_frames() -- duplicated rather
    than imported since smoke_test.py is a standalone script (importing it
    would re-run its own module-level login/test flow).
    """
    original_send = ws._ws.send

    async def send_and_print(data):
        print(f"[WS →] {data}")
        return await original_send(data)

    ws._ws.send = send_and_print


def _trace_ws_login(ws):
    """Wrap _build_auth_frame() so the login/auth frame sent during connect()
    is printed -- the actual frame put on the wire (user/auth/token/source/
    platform/version/sdk_version/sdk_date/conn_req_time/sessionValidation),
    not just what this script's own call sites requested.

    Must be installed BEFORE connect() -- that's where the frame is
    actually built and sent (inside _authenticate()), before ws._ws even
    exists, so _trace_ws_frames() (which wraps ws._ws.send) is installed
    too late to catch it.
    """
    original_build_auth_frame = ws._build_auth_frame

    def build_and_print():
        frame = original_build_auth_frame()
        print(f"[WS LOGIN →] {json.dumps(frame)}")
        return frame

    ws._build_auth_frame = build_and_print


def _trace_ws_connect_response(ws, index):
    """Wrap _authenticate() so the server's response to the connect/auth
    frame is printed -- the raw text frame _authenticate() itself parses
    to decide authenticated/not (message_code, format, per-exchange
    dividers, etc.), not just the request this script sent.

    Implemented by wrapping ws._ws.recv() for the duration of the
    _authenticate() call (restored afterwards) rather than duplicating
    _authenticate()'s own parsing/skip-binary-frames loop -- any binary
    frame that arrives before the text auth response (which
    _authenticate() skips over, see neo_api_client/websocket/feed/
    client.py) is silently skipped here too, since only string frames are
    printed.

    Must be installed BEFORE connect() -- same reasoning as
    _trace_ws_login()/_trace_ws_disconnect(): _authenticate() is called
    from inside connect(), so wrapping it has to happen before connect()
    is awaited. ws._ws itself doesn't exist yet at that point, but that's
    fine -- it's only read once authenticate_and_print() actually runs,
    by which time connect() has already assigned it.
    """
    original_authenticate = ws._authenticate

    async def authenticate_and_print():
        original_recv = ws._ws.recv

        async def recv_and_print(*args, **kwargs):
            raw = await original_recv(*args, **kwargs)
            if isinstance(raw, str):
                print(f"\n[WS #{index} CONNECT RESPONSE]")
                try:
                    print(json.dumps(json.loads(raw), indent=2))
                except ValueError:
                    print(raw)
            return raw

        ws._ws.recv = recv_and_print
        try:
            await original_authenticate()
        finally:
            ws._ws.recv = original_recv

    ws._authenticate = authenticate_and_print


# Subscribe acknowledgement (JSON control frame) -- see MSG_SUBSCRIBE_ACK in
# neo_api_client/websocket/feed/protocol.py. Hardcoded here rather than
# imported since it's an internal constant, not part of the package's public
# __init__.py exports.
#
# The backend team confirmed this SAME message_code (1109) carries two
# distinct cases, told apart by "error_code"/"description", not by a
# different message_code:
#   {"message_code":1109,"error_code":0,"description":"SUBSCRIBED",
#    "trading_symbols":{...},"data":{...}}
#   {"message_code":1109,"error_code":1,"description":"Session limit
#    exceeded"}
# The second one is the direct evidence this whole script exists to catch:
# it's delivered as an ordinary message ON THE FIRST (oldest) still-open
# connection the moment a NEW connection pushes the account past the
# server's connection limit -- not a close frame on that connection, an
# actual 1109 message with error_code=1. _handle_disconnect() (see
# _trace_ws_disconnect()) only fires later, if/when the server actually
# closes that socket -- this is the earlier, more direct signal.
MSG_SUBSCRIBE_ACK = 1109


def _trace_ws_subscribe_ack(ws, index, result):
    """Wrap _handle_text_frame() so every subscribe-acknowledgement frame
    (message_code 1109) is printed the instant it's received and handed off
    to the SDK's own handling (trading_symbols map, _subscribe_ack_event)
    unchanged -- confirms this script is actually seeing and correctly
    processing it, not silently dropping it.

    `result` is this connection's own dict from _connect_one() -- an
    error_code != 0 occurrence increments result["limit_exceeded_count"],
    the same way on_disconnect increments disconnect_count, so the final
    summary table (_print_summary()) reflects it too, not just the live
    console banner below.

    error_code == 0 ("SUBSCRIBED") is printed plainly; any other error_code
    (in particular error_code == 1 "Session limit exceeded") gets the same
    loud asterisk-banner treatment as _trace_ws_disconnect()'s eviction
    alert, since on THIS connection it's the earlier, more direct signal
    that the server is about to -- or already has -- evicted it in favor of
    a newer one, arriving as a message before (or even instead of, if the
    close frame is delayed/lost) the socket actually closes.

    Worth tracing explicitly here (rather than assuming it'll show up some
    other way) because subscribe_exchange() (the only subscribe this script
    sends, see _connect_one()) sends a plain {"event": "subscribeExchange"}
    frame with no "ack_symbol": true (see SFeedWebSocket.subscribe_exchange's
    own docstring: unlike the other subscribe_* methods, it doesn't go
    through _send_subscribe at all) -- so a 1109 arriving for it at all,
    let alone an error_code=1 one, isn't something this script could
    otherwise assume will happen.

    _handle_text_frame() is a *sync* method (not a coroutine), called
    directly from the receive loop as self._handle_text_frame(raw) -- the
    wrapper mirrors that (no async/await).

    Must be installed BEFORE connect() -- same reasoning as the other
    _trace_ws_*() helpers: the receive loop calls self._handle_text_frame
    by attribute lookup, so this has to be set on the instance up front to
    actually intercept it.
    """
    original_handle_text_frame = ws._handle_text_frame

    def handle_and_print(raw):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict) and data.get("message_code") == MSG_SUBSCRIBE_ACK:
            error_code = data.get("error_code")
            if error_code not in (0, None):
                result["limit_exceeded_count"] += 1
                print(
                    f"\n{'*' * 80}\n"
                    f"*** [WS #{index}] SUBSCRIBE-ACK ERROR at {time.strftime('%H:%M:%S')} -- "
                    f"error_code={error_code} description={data.get('description')!r}\n"
                    f"*** If this is 'Session limit exceeded', this connection has just been\n"
                    f"*** told (via a message, not yet necessarily a close frame) that a NEWER\n"
                    f"*** connection pushed the account past the server's connection limit.\n"
                    f"{'*' * 80}",
                    flush=True,
                )
            else:
                print(f"\n[WS #{index} SUBSCRIBE ACK] (message_code=1109)", flush=True)
            print(json.dumps(data, indent=2))
        return original_handle_text_frame(raw)

    ws._handle_text_frame = handle_and_print


def _trace_ws_disconnect(ws, index):
    """Wrap _handle_disconnect() so a disconnect is printed the instant
    it's detected -- with the close_code/close_reason the server's close
    frame carried, the direct evidence of a connection-limit eviction
    (e.g. a 3rd connection coming up kicking the 1st off).

    on_disconnect (set via ws.on_disconnect, used for the summary table's
    disconnect_count) fires too, but without close_code/close_reason --
    _handle_disconnect is where the SDK itself receives them (see
    _connection_closed_info() in neo_api_client/websocket/feed/client.py),
    before it decides whether/how to reconnect, so this is where to
    intercept them.

    Must be installed BEFORE connect() -- same reasoning as
    _trace_ws_login(): the receive loop calls self._handle_disconnect(...)
    by attribute lookup, so this has to be set on the instance up front to
    actually intercept it.
    """
    original_handle_disconnect = ws._handle_disconnect

    async def handle_and_print(close_code=None, close_reason=None):
        print(
            f"\n{'*' * 80}\n"
            f"*** [WS #{index}] SERVER DISCONNECTED at {time.strftime('%H:%M:%S')} -- "
            f"close_code={close_code} close_reason={close_reason!r}\n"
            f"*** This looks like the backend's WebSocket connection-limit eviction --\n"
            f"*** the client will now try to auto-reconnect "
            f"(up to {ws.max_reconnect_attempts} attempt(s), {ws.reconnect_delay}s apart).\n"
            f"{'*' * 80}",
            flush=True,
        )
        return await original_handle_disconnect(close_code=close_code, close_reason=close_reason)

    ws._handle_disconnect = handle_and_print


def _login():
    """TOTP login + validate, same credential source/.env keys as smoke_test.py.

    create_websocket() (called per-connection in _connect_one()) derives
    every WebSocket auth-frame credential (user=edit_sid, auth=edit_token,
    token=edit_token's trade token, ucc) from this session once it
    succeeds -- so getting TOTP_LOGIN + TOTP_VALIDATE right here is what
    makes every one of the parallel connections authenticate correctly.
    """
    consumer_key = config("NEO_CONSUMER_KEY", default=None)
    environment = config("NEO_ENVIRONMENT", default="uat")

    client = NeoAPI(
        consumer_key=consumer_key,
        environment=environment,
        access_token=None,
        neo_fin_key=None,
    )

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
    if totp_secret:
        totp_code = pyotp.TOTP(totp_secret).now()
        print(f"\n[AUTO-GENERATED TOTP]: {totp_code}")
    else:
        totp_code = input("\nNEO_TOTP_SECRET not set -- enter TOTP code: ").strip()
        print(f"\n[MANUAL TOTP]: {totp_code}")

    totp_login_params = {"mobile_number": mobile_number, "ucc": ucc, "totp": totp_code}
    print(f"\n{'=' * 80}\nTESTING: TOTP LOGIN\n{'=' * 80}")
    print("\nREQUEST:")
    print(json.dumps(totp_login_params, indent=2, default=str))
    login_response = client.totp_login(**totp_login_params)
    print("\nRESPONSE:")
    print(json.dumps(login_response, indent=2, default=str))

    print(f"\n{'=' * 80}\nTESTING: TOTP VALIDATE\n{'=' * 80}")
    print("\nREQUEST:")
    print(json.dumps({"mpin": mpin}, indent=2, default=str))
    validate_response = client.totp_validate(mpin=mpin)
    print("\nRESPONSE:")
    print(json.dumps(validate_response, indent=2, default=str))

    print("\n[AUTHENTICATED]")
    print("base_url:", client.api_client.configuration.base_url)
    print("sid:", client.api_client.configuration.sid)
    print("edit_sid:", client.api_client.configuration.edit_sid)
    print(
        "edit_token:",
        client.api_client.configuration.edit_token[:50] + "..."
        if client.api_client.configuration.edit_token
        else None,
    )

    return client


def _prompt_for_ws_url(client):
    """Ask whether to override the WebSocket URL create_websocket() would
    otherwise auto-resolve (sfeed_websocket_url, fetched from
    CONFIG_SERVICE_URL by resolve_dynamic_urls() during totp_validate();
    falling back to feed_url, then SFeedWebSocket's own hardcoded
    default).

    Returns the URL to pass to every create_websocket(url=...) call in
    this run, or None to let each connection auto-resolve it as usual.
    """
    cfg = client.api_client.configuration
    auto_url = cfg.sfeed_websocket_url or cfg.feed_url

    print("\n" + "=" * 80)
    print("WEBSOCKET URL")
    print("=" * 80)
    print(f"Auto-resolved (via CONFIG_SERVICE_URL): {auto_url or '(none -- SDK default)'}")

    answer = input(
        "\nEnter a WebSocket URL to use instead, or press Enter to use the auto-resolved one: "
    ).strip()

    if answer:
        print(
            f"\n[WEBSOCKET URL OVERRIDE] Using manually entered URL for all connections: {answer}"
        )
        return answer

    print("\n[WEBSOCKET URL] Using auto-resolved URL for all connections.")
    return None


async def _connect_one(client, index, ws_url, registry=None):
    """Open one independent WebSocket connection (its own TCP socket, same
    session credentials as every other connection in this run) and
    subscribe to market status (no tokens needed -- keeps this focused
    purely on the connection itself, not subscription bookkeeping).

    `ws_url` overrides the URL create_websocket() would otherwise
    auto-resolve (see _prompt_for_ws_url()) when not None.

    `registry`, when given, gets this connection's (index, ws, result)
    appended to it immediately -- i.e. before `await ws.connect()` even
    starts, let alone finishes -- so _monitor_connections() (running
    concurrently in _run()) can see and poll this connection's live
    ws.is_connected state while LATER connections are still being
    staggered in, not just once this whole function returns. That's what
    actually catches a connection-limit eviction of an EARLIER connection
    the instant a new one comes up, rather than only after every staggered
    connect attempt has finished.

    Never raises -- returns (ws, result); `ws` is None if the connect
    itself failed, so the caller can tell "never connected" apart from
    "connected, then something else went wrong". connect_count/
    disconnect_count (populated here and in _listen_one/_close_one) come
    from on_connect/on_disconnect, which also fire on the client's own
    automatic reconnect attempts -- a connection repeatedly disconnecting/
    reconnecting during the listen window is as informative here as one
    that never connects at all.
    """
    result = {
        "index": index,
        "connected": False,
        "connect_latency_ms": None,
        "connect_count": 0,
        "disconnect_count": 0,
        "messages_received": 0,
        "limit_exceeded_count": 0,
        "errors": [],
    }

    def _on_connect():
        result["connect_count"] += 1

    def _on_disconnect():
        result["disconnect_count"] += 1

    def _on_error(error):
        result["errors"].append(str(error))

    ws = client.create_websocket(url=ws_url) if ws_url else client.create_websocket()
    ws.on_connect = _on_connect
    ws.on_disconnect = _on_disconnect
    ws.on_error = _on_error
    if registry is not None:
        registry.append({"index": index, "ws": ws, "result": result})
    print(f"[WS #{index}] connecting -- url={ws.url}")
    _trace_ws_login(ws)
    _trace_ws_connect_response(ws, index)
    _trace_ws_subscribe_ack(ws, index, result)
    _trace_ws_disconnect(ws, index)

    start = time.perf_counter()
    try:
        await ws.connect()
    except Exception as e:
        result["errors"].append(f"{type(e).__name__}: {e}")
        print(f"[WS #{index}] CONNECT FAILED: {result['errors'][-1]}")
        return None, result

    result["connect_latency_ms"] = round((time.perf_counter() - start) * 1000, 2)
    result["connected"] = ws.is_connected
    print(f"[WS #{index}] connected={result['connected']} ({result['connect_latency_ms']} ms)")
    _trace_ws_frames(ws)

    try:
        await ws.subscribe_exchange()
    except Exception as e:
        result["errors"].append(f"{type(e).__name__}: {e}")
        print(f"[WS #{index}] subscribe failed: {result['errors'][-1]}")

    return ws, result


async def _listen_one(ws, result, duration):
    """Collect messages on an already-connected `ws` for `duration` seconds."""
    index = result["index"]
    try:
        result["messages_received"] = await _collect_for(ws, duration)
    except Exception as e:
        result["errors"].append(f"{type(e).__name__}: {e}")
        print(f"[WS #{index}] error while listening: {result['errors'][-1]}")


async def _close_one(ws, result):
    """Close one connection and print its final tally."""
    index = result["index"]
    with contextlib.suppress(Exception):
        await ws.close()
    print(
        f"[WS #{index}] closed -- messages={result['messages_received']} "
        f"connect_count={result['connect_count']} disconnect_count={result['disconnect_count']}"
    )


async def _monitor_connections(registry, stop_event, interval=MONITOR_INTERVAL_SECONDS):
    """Poll every registered connection's live ws.is_connected state every
    `interval` seconds and print a snapshot, for the entire run (started
    before the first connect attempt, stopped only after every connection
    has been explicitly closed at the end) -- not just during the
    explicit listen window.

    This is what actually proves an already-open connection is being
    watched while LATER connections are still being staggered in: a
    connection-limit eviction of an earlier connection shows up here as
    that connection's row flipping to connected=False in the very next
    snapshot after a new one comes up, correlated by wall-clock time
    against the "[WS #N] connected=True" line that triggered it -- not
    just inferred after the fact from the final summary table.

    Reads ws.is_connected directly (the SDK's own authoritative socket
    state, see SFeedWebSocket.is_connected) rather than relying solely on
    the on_disconnect-driven disconnect_count in `result`, so a snapshot
    is accurate even in the narrow window between the server closing the
    socket and that connection's _handle_disconnect() callback (which is
    what eventually increments disconnect_count) actually running.

    `registry` is mutated in place by _connect_one() as each connection is
    created -- read fresh on every iteration (not snapshotted once) so
    connections staggered in after this task starts are picked up too.
    """
    while not stop_event.is_set():
        if registry:
            print(
                f"\n[MONITOR {time.strftime('%H:%M:%S')}] "
                f"live status of {len(registry)} tracked connection(s):"
            )
            for entry in registry:
                ws, result = entry["ws"], entry["result"]
                print(
                    f"  WS #{entry['index']:<3} connected={str(ws.is_connected):<5} "
                    f"connect_count={result['connect_count']:<3} "
                    f"disconnect_count={result['disconnect_count']}"
                )
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=interval)


async def _run(client, count, duration, ws_url=None, stagger=CONNECT_STAGGER_SECONDS):
    """Open `count` WebSockets `stagger` seconds apart (so their open
    order -- and therefore which one is "oldest" when the server's limit
    kicks in -- is unambiguous from this script's own logs), hold
    whichever ones connected open for `duration` seconds, then disconnect
    all of them together.

    Starting each connection `stagger` seconds after the previous one
    (rather than all at once) does not delay the others' listening --
    each connection, once connected, listens concurrently with every
    other one already up; only the *start* of each connect attempt is
    staggered.
    """
    print(
        f"\nOpening {count} independent WebSocket connections, "
        f"{stagger}s apart (so eviction order is unambiguous)...\n"
    )

    # Shared with every _connect_one() call below -- populated as each
    # connection is created (before its own connect() even starts), so the
    # monitor can watch already-open connections for a limit-eviction
    # while later ones are still being staggered in, not just after the
    # whole staggered batch finishes connecting.
    registry = []
    stop_monitor = asyncio.Event()
    monitor_task = asyncio.create_task(_monitor_connections(registry, stop_monitor))

    tasks = []
    for i in range(count):
        tasks.append(asyncio.create_task(_connect_one(client, i + 1, ws_url, registry)))
        if i < count - 1:
            await asyncio.sleep(stagger)
    connect_results = await asyncio.gather(*tasks)

    connected = [(ws, result) for ws, result in connect_results if ws is not None]
    print(
        f"\n{len(connected)}/{count} connection(s) established -- holding all open and "
        f"listening for {duration} more second(s) before disconnecting...\n"
    )

    if connected:
        await asyncio.gather(*(_listen_one(ws, result, duration) for ws, result in connected))

    print(f"\nListen window elapsed -- disconnecting all {len(connected)} connection(s)...\n")
    if connected:
        await asyncio.gather(*(_close_one(ws, result) for ws, result in connected))

    stop_monitor.set()
    with contextlib.suppress(asyncio.CancelledError):
        await monitor_task

    return [result for _, result in connect_results]


def _print_summary(results):
    print("\n" + "=" * 100)
    print(f"WEBSOCKET CONNECTION LIMIT CHECK ({len(results)} parallel connections)")
    print("=" * 100)
    header = (
        f"{'#':<4}{'Connected':<11}{'Latency(ms)':<13}{'Msgs':<7}"
        f"{'Connects':<10}{'Disconnects':<13}{'LimitMsgs':<11}Errors"
    )
    print(header)
    for r in results:
        print(
            f"{r['index']:<4}{str(r['connected']):<11}"
            f"{str(r['connect_latency_ms']):<13}{r['messages_received']:<7}"
            f"{r['connect_count']:<10}{r['disconnect_count']:<13}"
            f"{r['limit_exceeded_count']:<11}"
            f"{'; '.join(r['errors']) if r['errors'] else ''}"
        )

    connected_count = sum(1 for r in results if r["connected"])
    failed_count = len(results) - connected_count
    flaky_count = sum(1 for r in results if r["connected"] and r["disconnect_count"] > 0)
    limit_msg_count = sum(1 for r in results if r["limit_exceeded_count"] > 0)

    print("-" * 100)
    print(f"Connected immediately: {connected_count}/{len(results)}")
    print(f"Failed to connect:     {failed_count}/{len(results)}")
    print(f"Disconnected/reconnected at least once during the window: {flaky_count}/{len(results)}")
    print(
        f"Received a 'Session limit exceeded' (message_code 1109, error_code!=0) "
        f"message: {limit_msg_count}/{len(results)}"
    )

    if failed_count:
        print(
            "\n[NOTE] One or more connections failed outright -- this is consistent "
            "with the backend-enforced per-account WebSocket connection limit the "
            "backend team mentioned."
        )
    if limit_msg_count:
        print(
            "\n[NOTE] One or more connections were explicitly told (via a 1109 "
            "message, not just a close frame) that a newer connection pushed the "
            "account past the server's connection limit -- direct confirmation of "
            "the eviction mechanism, independent of whether the socket actually "
            "closed afterward."
        )
    if flaky_count:
        print(
            "\n[NOTE] One or more connections that did connect were later dropped "
            "(and the SDK's own auto-reconnect kicked in) -- also consistent with a "
            "connection limit enforced after the fact, e.g. the backend keeping "
            "only the most recently opened N connections alive."
        )
    if not failed_count and not flaky_count and not limit_msg_count:
        print(
            f"\n[NOTE] All {len(results)} connections connected and stayed connected "
            "for the full window -- no connection limit observed at this count."
        )


def main():
    client = _login()
    ws_url = _prompt_for_ws_url(client)
    results = asyncio.run(_run(client, NUM_CONNECTIONS, LISTEN_SECONDS, ws_url))
    _print_summary(results)

    with contextlib.suppress(Exception):
        client.logout()


if __name__ == "__main__":
    main()
