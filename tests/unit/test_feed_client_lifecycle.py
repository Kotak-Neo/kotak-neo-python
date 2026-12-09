"""End-to-end lifecycle coverage for SFeedWebSocket.

Drives connect() -> authenticate -> receive-loop -> subscribe -> close using a
scripted fake async WebSocket injected in place of ``websockets.connect``.
"""

import asyncio
import json
import struct
import time

import pytest

pytest.importorskip("websockets")

from neo_api_client.websocket import feed as feed_module  # noqa: E402
from neo_api_client.websocket.feed import SFeedWebSocket, WsToken  # noqa: E402
from neo_api_client.websocket.feed import client as _client_mod  # noqa: E402
from neo_api_client.websocket.feed.exceptions import NotConnectedError  # noqa: E402
from neo_api_client.websocket.feed.protocol import (  # noqa: E402
    HEADER_SIZE,
    MSG_CAS_CHANGE,
    MSG_MARKET_OPEN,
    MSG_MARKET_PICTURE,
)

_AUTH_OK = json.dumps({
    "message_code": 1119,
    "format": "native_batch",
    "exchanges": {"nse_cm": {"value": 1, "divider": 100}},
})

_MINI_BODY = struct.Struct("<IqIqIiiIBI")
_MP_BODY = struct.Struct("<IqqqqqIIIIIqIIIIhiIdiIIIIIBI")
_DEPTH_ROW = struct.Struct("<qii")


def _market_status_frame():
    return struct.Struct("<HHbBBBB").pack(HEADER_SIZE, MSG_MARKET_OPEN, 1, 0, 0, 0, 0)


def _cas_change_frame(
    token,
    ref_price_paise,
    imbalance_qty=0,
    imbalance_qty_at_market=0,
    timestamp=1234567890,
    cts_vwap_paise=0,
    index_name=b"",
):
    """A message_code 104 (CAS reference-price/imbalance) frame for `token`,
    decodes to nse_cm|<token> -- same instrument-token shape as scrip/depth,
    so trading_symbol enrichment applies to it too."""
    body = struct.Struct("<IIqqqi21s18s").pack(
        token,
        ref_price_paise,
        imbalance_qty,
        imbalance_qty_at_market,
        timestamp,
        cts_vwap_paise,
        index_name,
        b"",  # reserved[18], unused
    )
    header = struct.Struct("<HHbBBBB").pack(HEADER_SIZE + len(body), MSG_CAS_CHANGE, 1, 0, 0, 0, 0)
    return header + body


def _legacy_cas_change_frame(token, ref_price_paise, imbalance_qty=0, imbalance_qty_at_market=0):
    """The 48-byte-total CAS frame some backends still send (no timestamp/
    cts_vwap/index_name) -- a production feed was observed sending this
    shape after the CAS update shipped."""
    body = struct.Struct("<IIqq15s").pack(
        token, ref_price_paise, imbalance_qty, imbalance_qty_at_market, b""
    )
    header = struct.Struct("<HHbBBBB").pack(HEADER_SIZE + len(body), MSG_CAS_CHANGE, 1, 0, 0, 0, 0)
    return header + body


def _mini_frame(token, last_traded_price_paise):
    """A level-1 (mini touch line) frame for `token`, decodes to nse_cm|<token>."""
    body = _MINI_BODY.pack(
        token,
        1234567890,  # last_trade_time
        last_traded_price_paise,
        10,  # last_trade_qty
        149900,  # close_price
        123,  # net_chg_percent
        150,  # net_chg
        1,  # market_lot
        2,  # precision
        1,  # multiplier
    )
    header = struct.Struct("<HHbBBBB").pack(
        HEADER_SIZE + len(body), MSG_MARKET_PICTURE, 1, 1, 0, 0, 0
    )
    return header + body


def _depth_frame(token, level=4, buy_n=1, sell_n=1):
    """A level-4/8/16 (touch line / depth / full depth) frame for `token`,
    decodes to a distinct SFeedScrip -- same instrument as _mini_frame's
    SFeedScripLite, but a different message type/level."""
    body = _MP_BODY.pack(
        token,
        1000,  # total_buy_qty
        2000,  # total_sell_qty
        50000,  # volume_traded_today
        1234567890,  # last_trade_time
        1234567891,  # last_update_time
        150000,  # open_price
        149000,  # close_price
        151000,  # high_price
        148000,  # low_price
        150050,  # last_traded_price
        10,  # last_trade_qty
        150025,  # avg_trade_price
        0,  # _indicative_close
        buy_n,
        sell_n,
        0,  # _trading_status
        123,  # net_chg_percent
        500,  # open_interest
        1234567.0,  # total_traded_value
        105,  # net_chg
        165000,  # upper_circuit
        135000,  # lower_circuit
        200000,  # yearly_high
        100000,  # yearly_low
        1,  # market_lot
        2,  # precision
        1,  # multiplier
    )
    fixed = body.ljust(144 - HEADER_SIZE, b"\x00")
    rows = b""
    for i in range(buy_n + sell_n):
        rows += _DEPTH_ROW.pack(100 + i, 150000 + i * 100, 5 + i)
    payload = fixed + rows
    header = struct.Struct("<HHbBBBB").pack(
        HEADER_SIZE + len(payload), MSG_MARKET_PICTURE, 1, level, 0, 0, 0
    )
    return header + payload


class FakeAsyncWS:
    """Scripted async WebSocket. ``incoming`` is a list of frames recv() yields;
    once exhausted, recv() blocks (simulating an idle live feed)."""

    def __init__(self, incoming):
        self.sent = []
        self._incoming = list(incoming)
        self.state = type("S", (), {"name": "OPEN"})()
        self.closed = False

    async def send(self, data):
        self.sent.append(data)

    async def recv(self):
        if self._incoming:
            return self._incoming.pop(0)
        # No more scripted frames: block until cancelled (idle feed).
        await asyncio.sleep(3600)

    async def close(self):
        self.closed = True
        self.state = type("S", (), {"name": "CLOSED"})()


def _patch_connect(monkeypatch, fake):
    async def fake_connect(url, **kwargs):
        return fake

    monkeypatch.setattr(_client_mod.websockets, "connect", fake_connect)


# ---- auth frame credential defaults --------------------------------------


def test_auth_defaults_to_sid_when_given():
    """Some endpoints (e.g. the beta feed) reject the connection a few
    seconds in unless auth matches a real session's sid -- auth must default
    to sid, not the hardcoded demo placeholder, whenever a real sid is given."""
    ws = SFeedWebSocket(access_token="TOKEN", sid="SID123", url="wss://fake/feed")
    assert ws.auth == "SID123"


def test_auth_explicit_override_wins_over_sid():
    ws = SFeedWebSocket(sid="SID123", url="wss://fake/feed", auth="explicit-auth")
    assert ws.auth == "explicit-auth"


def test_auth_falls_back_to_placeholder_without_sid():
    """No real session available (e.g. constructing without sid, as in demos
    and most other tests here) -- falls back to the original demo placeholder."""
    ws = SFeedWebSocket(url="wss://fake/feed")
    assert ws.auth == "1"


def test_user_defaults_to_ucc_when_given():
    ws = SFeedWebSocket(ucc="ABC123", url="wss://fake/feed")
    assert ws.user == "ABC123"


def test_user_explicit_override_wins_over_ucc():
    ws = SFeedWebSocket(ucc="ABC123", url="wss://fake/feed", user="explicit-user")
    assert ws.user == "explicit-user"


def test_user_falls_back_to_placeholder_without_ucc():
    """No real session available -- falls back to the original demo placeholder."""
    ws = SFeedWebSocket(url="wss://fake/feed")
    assert ws.user == "neome"


def test_connect_authenticate_and_receive(monkeypatch):
    """Full happy path: connect, auth (dividers stored), decode a binary frame."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK, _market_status_frame()])
        _patch_connect(monkeypatch, fake)

        events = []
        ws = SFeedWebSocket(url="wss://fake/feed")
        ws.on_connect = lambda: events.append("connect")

        await ws.connect()
        # Auth response parsed -> dividers populated, on_connect fired.
        assert ws._authenticated is True
        assert ws.dividers == {1: 100}
        assert events == ["connect"]

        # The auth frame was sent.
        assert any("native_batch" in s for s in fake.sent)

        # Give the receive loop a moment to decode the market-status frame.
        msg = await asyncio.wait_for(ws._message_queue.get(), timeout=1.0)
        assert msg.type == "market_status"

        await ws.close()
        assert fake.closed is True

    asyncio.run(run())


def test_context_manager_and_async_iter(monkeypatch):
    """`async with` + `async for` iterate decoded messages."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK, _market_status_frame()])
        _patch_connect(monkeypatch, fake)

        received = []
        async with SFeedWebSocket(url="wss://fake/feed") as ws:
            async for msg in ws:
                received.append(msg)
                break  # one message is enough
        return received

    received = asyncio.run(run())
    assert len(received) == 1
    assert received[0].type == "market_status"


def test_connect_when_already_connected_raises(monkeypatch):
    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()
        try:
            await ws.connect()  # second connect -> AlreadyConnectedError
        finally:
            await ws.close()

    with pytest.raises(Exception, match="already connected"):
        asyncio.run(run())


def test_connect_socket_failure_wrapped(monkeypatch):
    async def run():
        async def boom(url, **kwargs):
            raise OSError("dns fail")

        monkeypatch.setattr(_client_mod.websockets, "connect", boom)
        # max_connect_retries=0: fail immediately, no retry delay to wait out.
        ws = SFeedWebSocket(url="wss://fake/feed", max_connect_retries=0)
        await ws.connect()

    with pytest.raises(Exception, match="Failed to connect"):
        asyncio.run(run())


def test_connect_retries_then_succeeds(monkeypatch):
    """The first couple of failures are retried; a later success within
    max_connect_retries is used, and no exception is raised."""

    async def run():
        attempts = []

        async def flaky(url, **kwargs):
            attempts.append(1)
            if len(attempts) < 3:
                raise OSError("transient")
            return FakeAsyncWS(incoming=[_AUTH_OK])

        monkeypatch.setattr(_client_mod.websockets, "connect", flaky)
        ws = SFeedWebSocket(
            url="wss://fake/feed",
            max_connect_retries=3,
            reconnect_delay=0,
        )
        await ws.connect()
        assert ws.is_connected
        assert len(attempts) == 3
        await ws.close()

    asyncio.run(run())


def test_connect_exhausts_all_retries_then_raises(monkeypatch):
    """After max_connect_retries+1 total failed attempts, the last error is
    wrapped and raised."""

    async def run():
        attempts = []

        async def always_boom(url, **kwargs):
            attempts.append(1)
            raise OSError(f"dns fail #{len(attempts)}")

        monkeypatch.setattr(_client_mod.websockets, "connect", always_boom)
        ws = SFeedWebSocket(
            url="wss://fake/feed",
            max_connect_retries=3,
            reconnect_delay=0,
        )
        await ws.connect()

    with pytest.raises(Exception, match="Failed to connect after 4 attempt"):
        asyncio.run(run())


def test_authenticate_timeout(monkeypatch):
    """recv() never yields a str -> auth times out."""

    async def run():
        class NeverAuth(FakeAsyncWS):
            async def recv(self):
                # Use asyncio.TimeoutError explicitly: on Python 3.10 it is a
                # distinct class from the builtin TimeoutError (they were merged
                # in 3.11), and the client catches asyncio.TimeoutError.
                raise asyncio.TimeoutError

        fake = NeverAuth(incoming=[])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()

    with pytest.raises(Exception, match="Authentication timeout"):
        asyncio.run(run())


def test_connect_authenticate_subscribe_unsubscribe_log_at_info(monkeypatch):
    """Successful connect/auth/subscribe/unsubscribe are visible at INFO --
    a customer running at the recommended INFO level (not the SDK-internal
    DEBUG level) must see confirmation the feed is healthy, not just errors."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)

        logged_events = []
        orig_info = _client_mod.logger.info

        def capture_info(event, **kwargs):
            logged_events.append(event)
            return orig_info(event, **kwargs)

        monkeypatch.setattr(_client_mod.logger, "info", capture_info)

        ws = SFeedWebSocket(url="wss://fake/feed", ack_wait_timeout=0.05)
        await ws.connect()
        await ws.subscribe_scrips([WsToken("nse_cm", "11536")])
        await ws.unsubscribe_scrips([WsToken("nse_cm", "11536")])
        await ws.close()
        return logged_events

    logged_events = asyncio.run(run())
    assert "sfeed_connected" in logged_events
    assert "sfeed_authenticated" in logged_events
    assert "sfeed_subscribed" in logged_events
    assert "sfeed_unsubscribed" in logged_events


def test_subscribe_over_live_connection(monkeypatch):
    """Subscribe/unsubscribe send frames over a live (fake) connection."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        # No subscribe ack is scripted; use a short ack_wait_timeout so the
        # (expected) wait-then-give-up doesn't slow the test down.
        ws = SFeedWebSocket(url="wss://fake/feed", ack_wait_timeout=0.05)
        await ws.connect()

        await ws.subscribe_scrips_lite([WsToken("nse_cm", "1")])
        await ws.subscribe_depth([WsToken("nse_cm", "2")])
        await ws.subscribe_full_depth([WsToken("nse_cm", "3")])
        await ws.subscribe_index([WsToken("nse_cm", "26000")])
        await ws.unsubscribe_scrips_lite([WsToken("nse_cm", "1")])
        await ws.unsubscribe_depth([WsToken("nse_cm", "2")])
        await ws.unsubscribe_full_depth([WsToken("nse_cm", "3")])
        await ws.unsubscribe_index([WsToken("nse_cm", "26000")])

        events = [json.loads(s)["event"] for s in fake.sent if s.startswith("{") and "event" in s]
        await ws.close()
        return events

    events = asyncio.run(run())
    assert "subscribeScripsLite" in events
    assert "subscribeDepth" in events
    assert "subscribeFullDepth" in events
    assert "subscribeIndices" in events
    assert "unsubscribeScripsLite" in events
    assert "unsubscribeDepth" in events
    assert "unsubscribeFullDepth" in events
    assert "unsubscribeIndices" in events


def test_subscribe_index_frame_includes_auction_false(monkeypatch):
    """subscribe_index() must send {"event": "subscribeIndices",
    "inputtoken": ..., "ack_symbol": true, "auction": false} -- the
    "auction" field is required by this intent specifically and is not
    sent by any other subscribe_*() method (see test below)."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed", ack_wait_timeout=0.05)
        await ws.connect()

        await ws.subscribe_index([WsToken("nse_cm", "Nifty 50")])

        frames = [json.loads(s) for s in fake.sent if s.startswith("{") and "event" in s]
        await ws.close()
        return frames

    frames = asyncio.run(run())
    frame = next(f for f in frames if f["event"] == "subscribeIndices")
    assert frame == {
        "event": "subscribeIndices",
        "inputtoken": "nse_cm|Nifty 50",
        "ack_symbol": True,
        "auction": False,
    }


def test_other_subscribe_frames_never_include_auction(monkeypatch):
    """Regression: "auction" is specific to subscribe_index() -- it must
    never appear on subscribe_scrips()/subscribe_scrips_lite()/
    subscribe_depth()/subscribe_full_depth() frames."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed", ack_wait_timeout=0.05)
        await ws.connect()

        await ws.subscribe_scrips([WsToken("nse_cm", "1")])
        await ws.subscribe_scrips_lite([WsToken("nse_cm", "2")])
        await ws.subscribe_depth([WsToken("nse_cm", "3")])
        await ws.subscribe_full_depth([WsToken("nse_cm", "4")])

        frames = [json.loads(s) for s in fake.sent if s.startswith("{") and "event" in s]
        await ws.close()
        return frames

    frames = asyncio.run(run())
    non_index_frames = [f for f in frames if f["event"] != "subscribeIndices"]
    assert len(non_index_frames) == 4
    assert all("auction" not in f for f in non_index_frames)


def test_subscribe_exchange_sends_frame_with_no_tokens(monkeypatch):
    """subscribe_exchange/unsubscribe_exchange take no arguments and send a
    plain {"event": ...} frame -- no inputtoken field at all."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()

        await ws.subscribe_exchange()
        await ws.unsubscribe_exchange()

        frames = [json.loads(s) for s in fake.sent if s.startswith("{") and "event" in s]
        await ws.close()
        return frames

    frames = asyncio.run(run())
    sub_frame = next(f for f in frames if f["event"] == "subscribeExchange")
    unsub_frame = next(f for f in frames if f["event"] == "unsubscribeExchange")
    assert sub_frame == {"event": "subscribeExchange"}
    assert unsub_frame == {"event": "unsubscribeExchange"}


def test_subscribe_exchange_raises_when_not_connected():
    ws = SFeedWebSocket(url="wss://fake/feed")

    async def run():
        await ws.subscribe_exchange()

    with pytest.raises(NotConnectedError):
        asyncio.run(run())


def test_unsubscribe_exchange_raises_when_not_connected():
    ws = SFeedWebSocket(url="wss://fake/feed")

    async def run():
        await ws.unsubscribe_exchange()

    with pytest.raises(NotConnectedError):
        asyncio.run(run())


def test_subscribe_exchange_send_failure_wrapped(monkeypatch):
    """A send failure during subscribe_exchange() is wrapped as SubscriptionError."""
    from neo_api_client.websocket.feed.exceptions import SubscriptionError

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()

        async def boom(*a, **k):
            raise RuntimeError("send broke")

        ws._ws.send = boom
        try:
            await ws.subscribe_exchange()
        finally:
            ws._connected = False

    with pytest.raises(SubscriptionError, match="Failed to subscribe"):
        asyncio.run(run())


def test_unsubscribe_exchange_send_failure_wrapped(monkeypatch):
    """A send failure during unsubscribe_exchange() is wrapped as SubscriptionError."""
    from neo_api_client.websocket.feed.exceptions import SubscriptionError

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()

        async def boom(*a, **k):
            raise RuntimeError("send broke")

        ws._ws.send = boom
        try:
            await ws.unsubscribe_exchange()
        finally:
            ws._connected = False

    with pytest.raises(SubscriptionError, match="Failed to unsubscribe"):
        asyncio.run(run())


@pytest.mark.parametrize("method_name", ["subscribe_exchange", "unsubscribe_exchange"])
@pytest.mark.parametrize(
    "call_args,call_kwargs",
    [
        (("nse_cm|11536",), {}),
        ((), {"tokens": ["nse_cm|11536"]}),
        ((), {"inputtoken": "nse_cm|11536"}),
    ],
)
def test_subscribe_exchange_rejects_any_argument(method_name, call_args, call_kwargs):
    """subscribe_exchange()/unsubscribe_exchange() take no arguments at all --
    a caller must not be able to pass tokens/inputtoken (or anything else),
    positionally or by keyword. Enforced by Python's own call signature, not
    just by convention -- this locks that in with a regression test."""
    ws = SFeedWebSocket(url="wss://fake/feed")
    method = getattr(ws, method_name)

    with pytest.raises(TypeError):
        method(*call_args, **call_kwargs)


def test_handle_disconnect_does_not_recurse_past_python_stack_limit(monkeypatch):
    """Regression: _handle_disconnect() must retry via a loop, not
    recursion. A recursive `await self._handle_disconnect()` on each failed
    attempt would add one stack frame per attempt and crash with
    RecursionError long before reaching a large max_reconnect_attempts (e.g.
    a caller wanting the feed to keep retrying through a multi-hour outage).
    Proven here by lowering the recursion limit far below the attempt count
    -- if this were still recursive, it would hit RecursionError
    immediately."""
    import sys

    async def always_fail(url, **kwargs):
        raise OSError("down")

    monkeypatch.setattr(_client_mod.websockets, "connect", always_fail)

    async def run():
        ws = SFeedWebSocket(url="wss://fake/feed", reconnect_delay=0, max_reconnect_attempts=500)
        ws._reconnect_count = 0
        await ws._handle_disconnect()
        return ws._reconnect_count

    original_limit = sys.getrecursionlimit()
    sys.setrecursionlimit(150)
    try:
        count = asyncio.run(run())
    finally:
        sys.setrecursionlimit(original_limit)

    assert count == 500  # ran all 500 attempts without RecursionError


def test_reconnect_resends_subscribe_exchange(monkeypatch):
    """After a reconnect, subscribe_exchange is re-sent same as per-token
    subscriptions -- the server forgets it on close, same as everything else."""
    import websockets

    async def run():
        class ClosingWS(FakeAsyncWS):
            async def recv(self):
                if self._incoming:
                    return self._incoming.pop(0)
                raise websockets.exceptions.ConnectionClosed(None, None)

        first = ClosingWS(incoming=[_AUTH_OK])
        second = FakeAsyncWS(incoming=[_AUTH_OK])
        sockets = [first, second]

        async def fake_connect(url, **kwargs):
            return sockets.pop(0)

        monkeypatch.setattr(_client_mod.websockets, "connect", fake_connect)

        ws = SFeedWebSocket(url="wss://fake/feed", reconnect_delay=0, max_reconnect_attempts=2)
        await ws.connect()
        await ws.subscribe_exchange()

        # Let the receive loop hit ConnectionClosed and reconnect.
        await asyncio.sleep(0.05)

        resent = [s for s in second.sent if "subscribeExchange" in s]
        await ws.close()
        return resent

    resent = asyncio.run(run())
    assert len(resent) >= 1


def test_reconnect_resubscribes(monkeypatch):
    """On ConnectionClosed the client reconnects and re-sends subscriptions."""
    import websockets

    async def run():
        # First socket: auth ok, then raises ConnectionClosed on next recv.
        class ClosingWS(FakeAsyncWS):
            async def recv(self):
                if self._incoming:
                    return self._incoming.pop(0)
                raise websockets.exceptions.ConnectionClosed(None, None)

        first = ClosingWS(incoming=[_AUTH_OK])
        second = FakeAsyncWS(incoming=[_AUTH_OK])
        sockets = [first, second]

        async def fake_connect(url, **kwargs):
            return sockets.pop(0)

        monkeypatch.setattr(_client_mod.websockets, "connect", fake_connect)

        # No subscribe ack is scripted on the first socket; use a short
        # ack_wait_timeout so the (expected) wait-then-give-up doesn't slow
        # the test down.
        ws = SFeedWebSocket(
            url="wss://fake/feed",
            reconnect_delay=0,
            max_reconnect_attempts=2,
            ack_wait_timeout=0.05,
        )
        await ws.connect()
        await ws.subscribe_scrips([WsToken("nse_cm", "11536")])

        # Let the receive loop hit ConnectionClosed and reconnect.
        await asyncio.sleep(0.05)

        # Second socket should have received the re-subscribe frame.
        resub = [s for s in second.sent if "subscribeScrips" in s]
        await ws.close()
        return resub

    resub = asyncio.run(run())
    assert len(resub) >= 1


def test_disconnect_logs_close_code_and_reason_from_server(monkeypatch):
    """When the server sends an actual close frame, its code/reason are
    logged on sfeed_disconnected -- the concrete answer to why the
    connection dropped, instead of that information being discarded."""
    import websockets
    from websockets.frames import Close

    async def run():
        class ClosingWS(FakeAsyncWS):
            async def recv(self):
                raise websockets.exceptions.ConnectionClosed(Close(1008, "policy violation"), None)

        async def fake_connect(url, **kwargs):
            return FakeAsyncWS(incoming=[_AUTH_OK])

        monkeypatch.setattr(_client_mod.websockets, "connect", fake_connect)

        ws = SFeedWebSocket(url="wss://fake/feed", reconnect_delay=0)
        ws._ws = ClosingWS(incoming=[])
        ws._connected = True

        logged = {}
        orig_warning = _client_mod.logger.warning

        def capture_warning(event, **kwargs):
            if event == "sfeed_disconnected":
                logged.update(kwargs)
            return orig_warning(event, **kwargs)

        monkeypatch.setattr(_client_mod.logger, "warning", capture_warning)

        await ws._receive_loop()
        return logged

    logged = asyncio.run(run())
    assert logged["close_code"] == 1008
    assert logged["close_reason"] == "policy violation"


def test_disconnect_without_close_frame_logs_abnormal_closure(monkeypatch):
    """No close frame at all (e.g. the connection just dropped) -> code 1006
    (RFC 6455 "abnormal closure"), without tripping `websockets`' own
    deprecated ConnectionClosed.code/.reason properties."""
    import warnings

    import websockets

    async def run():
        class ClosingWS(FakeAsyncWS):
            async def recv(self):
                raise websockets.exceptions.ConnectionClosed(None, None)

        async def fake_connect(url, **kwargs):
            return FakeAsyncWS(incoming=[_AUTH_OK])

        monkeypatch.setattr(_client_mod.websockets, "connect", fake_connect)

        ws = SFeedWebSocket(url="wss://fake/feed", reconnect_delay=0)
        ws._ws = ClosingWS(incoming=[])
        ws._connected = True

        logged = {}
        orig_warning = _client_mod.logger.warning

        def capture_warning(event, **kwargs):
            if event == "sfeed_disconnected":
                logged.update(kwargs)
            return orig_warning(event, **kwargs)

        monkeypatch.setattr(_client_mod.logger, "warning", capture_warning)

        await ws._receive_loop()
        return logged

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        logged = asyncio.run(run())

    assert logged["close_code"] == 1006
    assert logged["close_reason"] == ""


def test_connection_closed_info_falls_back_without_rcvd_attribute():
    """`websockets` releases before 13.1 have no `.rcvd` attribute at all on
    ConnectionClosed -- falls back to reading `.code`/`.reason` directly,
    since there's nothing else available on those versions."""

    class LegacyConnectionClosed:
        code = 1011
        reason = "internal error"

    assert _client_mod._connection_closed_info(LegacyConnectionClosed()) == (
        1011,
        "internal error",
    )


def test_reconnect_gives_up_after_max_attempts(monkeypatch):
    """_handle_disconnect stops after max_reconnect_attempts."""

    async def run():
        async def always_fail(url, **kwargs):
            raise OSError("still down")

        ws = SFeedWebSocket(url="wss://fake/feed", reconnect_delay=0, max_reconnect_attempts=2)
        # Pretend we were connected, then drive disconnect handling directly.
        monkeypatch.setattr(_client_mod.websockets, "connect", always_fail)
        errors = []
        ws.on_error = errors.append
        ws._reconnect_count = 0
        await ws._handle_disconnect()
        return ws._reconnect_count

    # Reaches the cap without hanging.
    count = asyncio.run(run())
    assert count == 2


def test_feed_module_reexports():
    """The feed package re-exports the client symbol."""
    assert feed_module.SFeedWebSocket is SFeedWebSocket


# ---- https -> wss URL normalization -----------------------------------------


def test_to_websocket_scheme_https_becomes_wss():
    assert (
        _client_mod._to_websocket_scheme("https://sfeed.kotaksecurities.com/apifeed")
        == "wss://sfeed.kotaksecurities.com/apifeed"
    )


def test_to_websocket_scheme_http_becomes_ws():
    assert _client_mod._to_websocket_scheme("http://fake/feed") == "ws://fake/feed"


def test_to_websocket_scheme_leaves_wss_unchanged():
    assert _client_mod._to_websocket_scheme("wss://fake/feed") == "wss://fake/feed"


def test_to_websocket_scheme_preserves_query_string():
    assert (
        _client_mod._to_websocket_scheme("https://fake/feed?a=1&b=2") == "wss://fake/feed?a=1&b=2"
    )


def test_sfeed_websocket_normalizes_https_url_to_wss():
    """A config-service-style https:// URL is usable directly by SFeedWebSocket."""
    ws = SFeedWebSocket(url="https://sfeed.kotaksecurities.com/apifeed")
    assert ws.url == "wss://sfeed.kotaksecurities.com/apifeed"


# ---- TLS verification -------------------------------------------------------


def test_connect_verifies_tls_by_default(monkeypatch):
    """Default connect() uses a cert-verifying SSL context for wss://."""

    async def run():
        captured = {}
        fake = FakeAsyncWS(incoming=[_AUTH_OK])

        async def fake_connect(url, **kwargs):
            captured["ssl"] = kwargs.get("ssl")
            return fake

        monkeypatch.setattr(_client_mod.websockets, "connect", fake_connect)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()
        await ws.close()
        return captured["ssl"]

    import ssl as _ssl

    ctx = asyncio.run(run())
    assert ctx is not None
    assert ctx.verify_mode == _ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def test_connect_verify_ssl_false_disables_and_warns(monkeypatch):
    """verify_ssl=False disables verification and emits a warning."""

    async def run():
        captured = {}
        fake = FakeAsyncWS(incoming=[_AUTH_OK])

        async def fake_connect(url, **kwargs):
            captured["ssl"] = kwargs.get("ssl")
            return fake

        monkeypatch.setattr(_client_mod.websockets, "connect", fake_connect)
        ws = SFeedWebSocket(url="wss://fake/feed", verify_ssl=False)
        await ws.connect()
        await ws.close()
        return captured["ssl"]

    import ssl as _ssl

    with pytest.warns(UserWarning, match="man-in-the-middle"):
        ctx = asyncio.run(run())

    assert ctx.verify_mode == _ssl.CERT_NONE
    assert ctx.check_hostname is False


# ---- __anext__ / is_connected -----------------------------------------------


def test_anext_raises_when_not_connected():
    ws = SFeedWebSocket(url="wss://fake/feed")

    async def run():
        await ws.__anext__()

    with pytest.raises(NotConnectedError):
        asyncio.run(run())


def test_anext_stops_iteration_when_disconnected_after_timeout():
    """_stopped (not just _connected) is what ends the iteration -- a bare
    disconnect alone must not end it, since the background auto-reconnect
    may still be in progress (see the two tests directly below)."""

    async def run():
        ws = SFeedWebSocket(url="wss://fake/feed")
        ws._connected = True  # connected but queue stays empty, no socket
        ws._stopped = False

        async def flip():
            await asyncio.sleep(0.05)
            ws._connected = False
            ws._stopped = True  # reconnect exhausted / gave up

        asyncio.create_task(flip())
        with pytest.raises(StopAsyncIteration):
            await ws.__anext__()

    asyncio.run(run())


def test_anext_keeps_waiting_through_a_disconnect_still_being_retried():
    """Regression: a disconnect alone (_connected=False) must not end the
    iteration while a background reconnect is still in progress (_stopped
    stays False) -- only once reconnection actually succeeds (delivering a
    message) or is exhausted (_stopped=True, covered above) should the
    caller see that reflected. Before this fix, __anext__() ended the
    iteration on the very next 1s poll after any disconnect, regardless of
    whether the SDK's own auto-reconnect was about to succeed."""

    async def run():
        ws = SFeedWebSocket(url="wss://fake/feed")
        ws._connected = True
        ws._stopped = False

        async def flaky():
            await asyncio.sleep(0.05)
            ws._connected = False  # disconnected, but _handle_disconnect() is "still retrying"
            await asyncio.sleep(0.1)
            ws._connected = True
            ws._message_queue.put_nowait("recovered")

        asyncio.create_task(flaky())
        return await ws.__anext__()

    assert asyncio.run(run()) == "recovered"


def test_anext_loops_after_timeout_then_returns():
    async def run():
        ws = SFeedWebSocket(url="wss://fake/feed")
        ws._connected = True
        ws._stopped = False

        async def deliver():
            await asyncio.sleep(1.2)  # force one wait_for timeout first
            ws._message_queue.put_nowait("late")

        asyncio.create_task(deliver())
        return await ws.__anext__()

    assert asyncio.run(run()) == "late"


def test_anext_survives_many_timeouts_without_recursion_error(monkeypatch):
    """A single __anext__() call must loop, not recurse, through repeated
    timeouts -- a recursive implementation adds one stack frame per timeout
    and eventually raises RecursionError on a long-idle connection (see
    review finding #6). The exact iteration count that trips
    RecursionError is Python-version/environment-dependent (async stack
    accounting differs from plain sync recursion), so this forces enough
    timeouts to reliably exceed it either way, and asserts the call still
    succeeds normally rather than crashing.
    """

    async def run():
        ws = SFeedWebSocket(url="wss://fake/feed")
        ws._connected = True
        ws._stopped = False

        # Real asyncio.wait_for with a 1.0s timeout would make this test
        # take hours; shrink the timeout only within the client module so
        # each "no data yet" cycle is fast.
        real_wait_for = asyncio.wait_for
        call_count = 0
        target = 60_000  # comfortably past where a recursive impl fails here

        async def fast_wait_for(aw, timeout):
            nonlocal call_count
            call_count += 1
            if call_count >= target:
                ws._message_queue.put_nowait("done")
            return await real_wait_for(aw, timeout=0.0001)

        monkeypatch.setattr(_client_mod.asyncio, "wait_for", fast_wait_for)

        return await ws.__anext__()

    assert asyncio.run(run()) == "done"


def test_is_connected_true_when_socket_has_no_state_or_closed():
    ws = SFeedWebSocket(url="wss://fake/feed")
    ws._connected = True
    ws._ws = object()  # no closed / state attribute -> assumed open
    assert ws.is_connected is True


# ---- receive loop callbacks -------------------------------------------------


def test_receive_loop_invokes_on_raw_and_ignores_text(monkeypatch):
    """on_raw fires for every frame; a post-auth text frame is ignored (no crash)."""

    async def run():
        # After auth, deliver a control text frame then a binary market-status frame.
        fake = FakeAsyncWS(incoming=[_AUTH_OK, '{"event":"ack"}', _market_status_frame()])
        _patch_connect(monkeypatch, fake)

        raw_frames = []
        ws = SFeedWebSocket(url="wss://fake/feed")
        ws.on_raw = raw_frames.append

        await ws.connect()
        # Let the receive loop process the ack (ignored) + binary (decoded).
        msg = await asyncio.wait_for(ws._message_queue.get(), timeout=1.0)
        await ws.close()
        return raw_frames, msg

    raw_frames, msg = asyncio.run(run())
    assert any(isinstance(f, str) for f in raw_frames)  # text ack seen by on_raw
    assert msg.type == "market_status"


# ---- _authenticate generic failure ------------------------------------------


def test_authenticate_generic_failure_wrapped(monkeypatch):
    """A non-timeout error during auth is wrapped as AuthenticationError."""

    async def run():
        class BadJSON(FakeAsyncWS):
            async def recv(self):
                return "not-json{"  # json.loads raises -> generic except branch

        fake = BadJSON(incoming=[])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()

    with pytest.raises(Exception, match="Authentication failed"):
        asyncio.run(run())


# ---- _handle_disconnect callback + no-op ------------------------------------


def test_handle_disconnect_fires_on_disconnect_and_stops_at_cap(monkeypatch):
    async def run():
        async def always_fail(url, **kwargs):
            raise OSError("down")

        monkeypatch.setattr(_client_mod.websockets, "connect", always_fail)
        ws = SFeedWebSocket(url="wss://fake/feed", reconnect_delay=0, max_reconnect_attempts=1)
        events = []
        ws.on_disconnect = lambda: events.append("disc")
        ws._reconnect_count = 0
        await ws._handle_disconnect()
        return ws._reconnect_count, events

    count, events = asyncio.run(run())
    assert count == 1
    assert events  # on_disconnect fired


def test_handle_disconnect_survives_raising_on_disconnect_callback(monkeypatch):
    """Regression: a buggy on_disconnect() must not kill the reconnect loop.

    Before this fix, on_disconnect() was called unguarded -- if it raised,
    the exception propagated straight out of _handle_disconnect(), so
    reconnection never happened and the receive task died silently with no
    further log output (matching a real customer report of the feed just
    going quiet after a disconnect)."""

    async def run():
        async def succeeds(url, **kwargs):
            return FakeAsyncWS(incoming=[_AUTH_OK])

        monkeypatch.setattr(_client_mod.websockets, "connect", succeeds)
        ws = SFeedWebSocket(url="wss://fake/feed", reconnect_delay=0, max_reconnect_attempts=2)

        def boom():
            raise RuntimeError("user callback bug")

        ws.on_disconnect = boom
        ws._reconnect_count = 0
        await ws._handle_disconnect()  # must not raise
        return ws._connected

    assert asyncio.run(run()) is True  # reconnected despite the callback bug


def test_handle_disconnect_survives_raising_on_error_callback(monkeypatch):
    """Regression: a buggy on_error() must not kill the reconnect loop
    either -- same failure mode as on_disconnect() above, triggered on a
    failed reconnect attempt instead of the initial disconnect."""

    async def run():
        async def always_fail(url, **kwargs):
            raise OSError("down")

        monkeypatch.setattr(_client_mod.websockets, "connect", always_fail)
        ws = SFeedWebSocket(url="wss://fake/feed", reconnect_delay=0, max_reconnect_attempts=2)

        def boom(e):
            raise RuntimeError("user callback bug")

        ws.on_error = boom
        ws._reconnect_count = 0
        await ws._handle_disconnect()  # must not raise
        return ws._reconnect_count

    assert asyncio.run(run()) == 2  # retried through the cap despite the callback bug


def test_reconnect_succeeds_despite_raising_on_connect_callback(monkeypatch):
    """Regression: a buggy on_connect() must not make a successful reconnect
    look like a failed attempt.

    on_connect() fires after the socket is already open, authenticated, and
    the receive task already started -- before this fix, letting it raise
    meant _handle_disconnect()'s `await self.connect()` call looked like it
    failed (caught by its own except Exception), even though the connection
    actually came up fine. That burned through max_reconnect_attempts
    against a connection that didn't need retrying, and logged a false
    "sfeed_reconnect_attempt_failed"/eventual exhaustion."""

    async def run():
        async def succeeds(url, **kwargs):
            return FakeAsyncWS(incoming=[_AUTH_OK])

        monkeypatch.setattr(_client_mod.websockets, "connect", succeeds)
        ws = SFeedWebSocket(url="wss://fake/feed", reconnect_delay=0, max_reconnect_attempts=2)

        def boom():
            raise RuntimeError("user callback bug")

        ws.on_connect = boom
        ws._reconnect_count = 0
        await ws._handle_disconnect()
        return ws._connected, ws._reconnect_count

    connected, reconnect_count = asyncio.run(run())
    assert connected is True
    assert (
        reconnect_count == 0
    )  # reset on the successful reconnect, not left at a failed-attempt count


# ---- _subscribe error wrapping ----------------------------------------------


def test_subscribe_send_failure_wrapped(monkeypatch):
    """A send failure during subscribe is wrapped as SubscriptionError."""
    from neo_api_client.websocket.feed.exceptions import SubscriptionError

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()

        async def boom(*a, **k):
            raise RuntimeError("send broke")

        ws._ws.send = boom
        try:
            await ws.subscribe_scrips([WsToken("nse_cm", "1")])
        finally:
            ws._connected = False

    with pytest.raises(SubscriptionError, match="Failed to subscribe"):
        asyncio.run(run())


def test_subscribe_over_limit_raises(monkeypatch):
    """Exceeding max_subscriptions raises SubscriptionError and sends nothing."""
    from neo_api_client.websocket.feed.exceptions import SubscriptionError

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed", max_subscriptions=1)
        await ws.connect()
        try:
            await ws.subscribe_scrips([WsToken("nse_cm", "1"), WsToken("nse_cm", "2")])
        finally:
            ws._connected = False

    with pytest.raises(SubscriptionError, match="limit exceeded"):
        asyncio.run(run())


# ---- authenticate: skip pre-auth binary frames + divider fallbacks ----------


def test_authenticate_skips_binary_and_uses_divider_fallbacks(monkeypatch):
    """Auth loop skips a leading binary frame before the JSON auth response,
    and the dividers loop tolerates a non-dict entry and a name-only entry
    resolved via EXCHANGE_NAME_TO_ID (client.py 278-283, 294-298)."""

    async def run():
        auth = json.dumps({
            "message_code": 1119,
            "format": "native_batch",
            "exchanges": {
                "nse_cm": {"value": 1, "divider": 100},
                "nse_fo": {"divider": 50},  # no "value" -> fallback to name map (id 2)
                "bogus": "not-a-dict",  # non-dict -> skipped
            },
        })
        # A binary frame arrives BEFORE the JSON auth response and must be skipped.
        fake = FakeAsyncWS(incoming=[b"\x00\x01binary-preamble", auth])
        _patch_connect(monkeypatch, fake)

        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()
        dividers = ws.dividers
        await ws.close()
        return dividers

    dividers = asyncio.run(run())
    assert dividers[1] == 100  # nse_cm by explicit value
    assert dividers[2] == 50  # nse_fo resolved via EXCHANGE_NAME_TO_ID fallback


# ---- _subscribe re-raises an inner SubscriptionError ------------------------


def test_subscribe_reraises_subscription_error(monkeypatch):
    """If sending a subscribe frame raises SubscriptionError, it propagates
    unchanged rather than being re-wrapped (client.py line 409)."""
    from neo_api_client.websocket.feed.exceptions import SubscriptionError

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()

        async def raise_sub_error(*a, **k):
            raise SubscriptionError("inner limit hit")

        monkeypatch.setattr(ws, "_send_subscribe", raise_sub_error)
        try:
            await ws.subscribe_scrips([WsToken("nse_cm", "1")])
        finally:
            ws._connected = False

    with pytest.raises(SubscriptionError, match="inner limit hit"):
        asyncio.run(run())


# ---- remaining auth / connect branch edges ----------------------------------


def test_authenticate_exhausts_without_json_response(monkeypatch):
    """If 10 frames arrive and none is a str, the auth loop gives up (278->283)."""

    async def run():
        # Only binary frames -> `data` stays None -> "Unexpected auth response".
        fake = FakeAsyncWS(incoming=[b"\x00" * 4] * 12)
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()

    with pytest.raises(Exception, match="Unexpected auth response"):
        asyncio.run(run())


def test_authenticate_skips_unresolvable_exchange(monkeypatch):
    """A dict exchange entry with no 'value' and an unknown name yields no id,
    so it is skipped (298->294)."""

    async def run():
        auth = json.dumps({
            "message_code": 1119,
            "format": "native_batch",
            "exchanges": {
                "nse_cm": {"value": 1, "divider": 100},
                "totally_unknown_exchange": {"divider": 25},  # no value, unknown name
            },
        })
        fake = FakeAsyncWS(incoming=[auth])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()
        dividers = ws.dividers
        await ws.close()
        return dividers

    dividers = asyncio.run(run())
    assert dividers == {1: 100}  # unknown exchange skipped, no bogus entry added


def test_connect_plain_ws_scheme_skips_ssl(monkeypatch):
    """A ws:// (non-TLS) URL connects with ssl=None (217->231 false branch)."""

    async def run():
        captured = {}

        async def fake_connect(url, **kwargs):
            captured["ssl"] = kwargs.get("ssl")
            return FakeAsyncWS(incoming=[_AUTH_OK])

        monkeypatch.setattr(_client_mod.websockets, "connect", fake_connect)
        ws = SFeedWebSocket(url="ws://localhost:9000/feed")
        await ws.connect()
        await ws.close()
        return captured["ssl"]

    assert asyncio.run(run()) is None  # no TLS context for ws://


# ---- trading_symbol map (subscribe ack 1109) --------------------------------

_SUBSCRIBE_ACK = json.dumps({
    "message_code": 1109,
    "message": "Subscribed",
    "trading_symbols": {
        "nse_cm|2885": "RELIANCE-EQ",
        "nse_cm|22": "ACC-EQ",
    },
})


def test_subscribe_ack_populates_trading_symbol_map(monkeypatch):
    """A 1109 'Subscribed' ack builds the exchange|token -> symbol map."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK, _SUBSCRIBE_ACK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()
        await asyncio.sleep(0.05)  # let the receive loop consume the ack
        symbols = ws.trading_symbols
        await ws.close()
        return symbols

    symbols = asyncio.run(run())
    assert symbols["nse_cm|2885"] == "RELIANCE-EQ"
    assert symbols["nse_cm|22"] == "ACC-EQ"


def test_handle_text_frame_ignores_non_ack_and_malformed():
    """Non-1109 control frames and malformed JSON leave the map untouched."""
    ws = SFeedWebSocket(url="wss://fake/feed")
    ws._handle_text_frame('{"message_code": 9999, "foo": "bar"}')
    ws._handle_text_frame("not-json{")
    ws._handle_text_frame(json.dumps(["a", "list"]))
    ws._handle_text_frame(json.dumps({"message_code": 1109}))  # no trading_symbols
    ws._handle_text_frame(json.dumps({"message_code": 1109, "trading_symbols": "oops"}))
    assert ws.trading_symbols == {}


def test_subscribe_ack_skips_non_string_entries():
    """Ack entries with non-string keys/values are skipped; valid ones kept."""
    ws = SFeedWebSocket(url="wss://fake/feed")
    ws._handle_text_frame(
        json.dumps({
            "message_code": 1109,
            "trading_symbols": {
                "nse_cm|2885": "RELIANCE-EQ",  # valid
                "nse_cm|99": 12345,  # non-string value -> skipped
            },
        })
    )
    assert ws.trading_symbols == {"nse_cm|2885": "RELIANCE-EQ"}


def test_feed_message_enriched_with_trading_symbol():
    """A decoded message is stamped with its trading_symbol from the map."""
    from neo_api_client.websocket.feed.models import SFeedScripLite

    ws = SFeedWebSocket(url="wss://fake/feed")
    ws._trading_symbols = {"nse_cm|2885": "RELIANCE-EQ"}

    msg = SFeedScripLite(
        exchange_segment="nse_cm",
        instrument_token="2885",
        last_traded_price=1.0,
        last_trade_time=0,
        last_trade_qty=0,
        close_price=0.0,
        net_change=0.0,
        net_change_percent=0.0,
        market_lot=1,
        precision=2,
        multiplier=1,
    )
    assert ws._trading_symbol_for(msg) == "RELIANCE-EQ"

    # Unknown token -> no symbol.
    other = msg.model_copy(update={"instrument_token": "999"})
    assert ws._trading_symbol_for(other) is None


def test_index_trading_symbol_resolved_by_name_not_instrument_token():
    """Indices are subscribed by name (WsToken("nse_cm", "Nifty 50")), so the
    ack's trading_symbols map is keyed by that name -- not by the numeric
    instrument_token the server resolves the index to in the streamed
    message. _trading_symbol_for() must fall back to a name-keyed lookup for
    index messages instead of returning None."""
    from neo_api_client.websocket.feed.models import SFeedIndex

    ws = SFeedWebSocket(url="wss://fake/feed")
    ws._trading_symbols = {"nse_cm|Nifty 50": "Nifty 50-IN"}

    msg = SFeedIndex(
        exchange_segment="nse_cm",
        instrument_token="4247863880",
        name="Nifty 50",
        last_traded_price=24471.7,
        open_price=24575.1,
        high_price=24576.85,
        low_price=24429.25,
        close_price=24583.8,
        change=-112.1,
        net_change_percent=-0.46,
        yearly_high=26373.2,
        yearly_low=22182.55,
        last_trade_time=1786442392,
        precision=2,
        multiplier=0.01,
    )
    assert ws._trading_symbol_for(msg) == "Nifty 50-IN"

    # Unknown name -> no symbol.
    other = msg.model_copy(update={"name": "Unknown Index"})
    assert ws._trading_symbol_for(other) is None


def test_cas_change_trading_symbol_resolved_via_own_index_name_field():
    """A CasChange about an index carries the index's name directly in its
    own index_name field (decoded from the wire), so it resolves via the
    same name-keyed trading_symbols lookup SFeedIndex uses -- independent of
    whether an SFeedIndex message for the same token has been seen yet (CAS
    and index packets for the same instrument can arrive in either order)."""
    from neo_api_client.websocket.feed.models import SFeedCasChange

    ws = SFeedWebSocket(url="wss://fake/feed")
    ws._trading_symbols = {"nse_cm|Nifty 50": "Nifty 50-IN"}

    cas_msg = SFeedCasChange(
        exchange_segment="nse_cm",
        instrument_token="4247863880",
        ref_price=0.0,
        imbalance_qty=0,
        imbalance_qty_at_market=0,
        timestamp=1796281145,
        cts_vwap=23463.9,
        index_name="Nifty 50",
    )
    assert ws._trading_symbol_for(cas_msg) == "Nifty 50-IN"

    # Blank index_name (the usual per-stock CAS shape) -> no fallback, stays
    # unresolved same as an unknown token would.
    other = cas_msg.model_copy(update={"index_name": ""})
    assert ws._trading_symbol_for(other) is None


def test_market_status_frame_never_gets_trading_symbol_enrichment(monkeypatch):
    """SFeedMarketStatus has no trading_symbol field at all -- even if a
    coincidental map entry exists at the same "exchange|" (empty token) key
    a lookup would use, enrichment must be skipped entirely, not attempted
    (attempting it would crash: there's no attribute to set)."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()
        ws._trading_symbols = {"nse_cm|": "MARKET-STATUS"}
        ws._handle_binary_frame(_market_status_frame())
        msg = await asyncio.wait_for(ws._message_queue.get(), timeout=1.0)
        await ws.close()
        return msg

    msg = asyncio.run(run())
    assert msg.type == "market_status"
    assert not hasattr(msg, "trading_symbol")


def test_scrip_message_with_unresolved_symbol_delivered_with_none(monkeypatch):
    """A non-market-status message with no matching entry in
    _trading_symbols (e.g. delivered outside any ack-wait window, or for a
    token no ack ever covered) is still delivered -- trading_symbol just
    stays at its default None, the assignment is skipped rather than forced."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()
        assert ws._trading_symbols == {}
        ws._handle_binary_frame(_mini_frame(11536, 150050))
        msg = await asyncio.wait_for(ws._message_queue.get(), timeout=1.0)
        await ws.close()
        return msg

    msg = asyncio.run(run())
    assert msg.type == "scrip_lite"
    assert msg.trading_symbol is None


def test_cas_change_frame_gets_trading_symbol_enrichment(monkeypatch):
    """SFeedCasChange has a real instrument_token (unlike SFeedMarketStatus),
    so it goes through the normal trading_symbol enrichment path -- no
    special-casing needed, unlike _deliver_message's SFeedMarketStatus skip."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()
        ws._trading_symbols = {"nse_cm|1333": "RELIANCE-EQ"}
        ws._handle_binary_frame(_cas_change_frame(1333, 72005, 1500, 250))
        msg = await asyncio.wait_for(ws._message_queue.get(), timeout=1.0)
        await ws.close()
        return msg

    msg = asyncio.run(run())
    assert msg.type == "cas_change"
    assert msg.instrument_token == "1333"
    assert msg.trading_symbol == "RELIANCE-EQ"
    assert msg.ref_price == pytest.approx(720.05)
    assert msg.imbalance_qty == 1500
    assert msg.imbalance_qty_at_market == 250


def test_all_zero_cas_change_frame_never_reaches_queue(monkeypatch):
    """Outside the CAS window the exchange still broadcasts this packet but
    with everything zeroed -- must be dropped end-to-end (never delivered),
    not just decoded-then-ignored. Verified by sending a real frame right
    after it and confirming that's the ONLY thing that comes out the queue."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()
        ws._handle_binary_frame(
            _cas_change_frame(1333, 0, 0, 0, timestamp=0)
        )  # all zero -- dropped
        ws._handle_binary_frame(_mini_frame(11536, 150050))  # real data -- delivered
        msg = await asyncio.wait_for(ws._message_queue.get(), timeout=1.0)
        assert ws._message_queue.empty()  # nothing else queued -- the zero frame was dropped
        await ws.close()
        return msg

    msg = asyncio.run(run())
    assert msg.type == "scrip_lite"
    assert msg.instrument_token == "11536"


def test_index_cas_change_frame_reaches_queue_despite_zero_imbalance_fields(monkeypatch):
    """An index's own CAS packet has no order book, so ref_price/
    imbalance_qty/imbalance_qty_at_market are always zero -- but
    timestamp/index_name are populated (confirmed from a real packet). Must
    still be delivered, not dropped by the all-zero check, and its
    trading_symbol resolves via its own index_name field."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()
        ws._trading_symbols = {"nse_cm|Nifty 50": "Nifty 50-IN"}
        ws._handle_binary_frame(
            _cas_change_frame(
                4247863880,
                0,
                0,
                0,
                timestamp=1796281145,
                cts_vwap_paise=2346390,
                index_name=b"Nifty 50",
            )
        )
        msg = await asyncio.wait_for(ws._message_queue.get(), timeout=1.0)
        await ws.close()
        return msg

    msg = asyncio.run(run())
    assert msg.type == "cas_change"
    assert msg.instrument_token == "4247863880"
    assert msg.index_name == "Nifty 50"
    assert msg.trading_symbol == "Nifty 50-IN"


def test_legacy_cas_change_frame_does_not_crash_the_receive_loop(monkeypatch):
    """Regression: a production feed was observed still sending the
    legacy, 48-byte-total CAS frame (no timestamp/cts_vwap/index_name)
    after the CAS update shipped. Decoding it inside the real receive
    loop (not just the protocol decoder directly) must not raise or kill
    the connection -- the message is still delivered, with the three new
    fields defaulted."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()
        ws._handle_binary_frame(_legacy_cas_change_frame(1333, 72005, 1500, 250))
        msg = await asyncio.wait_for(ws._message_queue.get(), timeout=1.0)
        await ws.close()
        return msg

    msg = asyncio.run(run())
    assert msg.type == "cas_change"
    assert msg.instrument_token == "1333"
    assert msg.ref_price == pytest.approx(720.05)
    assert msg.timestamp == 0
    assert msg.cts_vwap == 0.0
    assert msg.index_name == ""


def test_data_frame_ahead_of_ack_is_withheld_then_delivered_enriched(monkeypatch):
    """A price tick that arrives on the wire BEFORE its subscribe ack must
    still be delivered eventually, enriched with the correct trading_symbol
    -- not dropped, and not delivered early with trading_symbol=None.
    """

    async def run():
        ack = json.dumps({
            "message_code": 1109,
            "trading_symbols": {"nse_cm|2885": "RELIANCE-EQ"},
        })
        # The price tick arrives on the wire BEFORE the ack.
        fake = FakeAsyncWS(incoming=[_AUTH_OK, _mini_frame(2885, 150050), ack])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()

        await ws.subscribe_scrips([WsToken("nse_cm", "2885")])

        msg = await asyncio.wait_for(ws._message_queue.get(), timeout=1.0)
        await ws.close()
        return msg

    msg = asyncio.run(run())
    assert msg.trading_symbol == "RELIANCE-EQ"


def test_binary_frame_withheld_while_ack_pending_only_latest_per_key_kept(monkeypatch):
    """While an ack is outstanding, only the LATEST message per instrument
    key is retained (each new one overwrites the previous) -- not queued as
    a backlog. Once the ack lands, exactly that latest message is delivered,
    enriched with the correct trading_symbol."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()

        # Simulate having just sent a subscribe (ack outstanding).
        ws._ack_pending = True
        ws._ack_deadline = time.monotonic() + 5.0

        # Two ticks for the SAME instrument (nse_cm|11536): stale then fresh.
        ws._handle_binary_frame(_mini_frame(11536, 100000))  # stale: 1000.00
        assert ws._message_queue.empty()
        assert ws.pending_message_count == 1

        ws._handle_binary_frame(_mini_frame(11536, 150050))  # fresh: 1500.50
        assert ws._message_queue.empty()
        assert ws.pending_message_count == 1  # overwritten, not appended

        # The ack arrives: the latest (fresh) message is flushed, enriched.
        ack = json.dumps({
            "message_code": 1109,
            "trading_symbols": {"nse_cm|11536": "RELIANCE-EQ"},
        })
        ws._handle_text_frame(ack)
        assert ws._ack_pending is False
        assert ws.pending_message_count == 0

        msg = await asyncio.wait_for(ws._message_queue.get(), timeout=1.0)
        await ws.close()
        return msg

    msg = asyncio.run(run())
    assert msg.trading_symbol == "RELIANCE-EQ"
    assert msg.last_traded_price == 1500.50  # the fresh tick, not the stale one


def test_binary_frame_delivered_immediately_after_ack_deadline_passes(monkeypatch):
    """If the ack never arrives, messages stop being withheld once
    ack_deadline passes -- the feed must not go silent indefinitely."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()

        ws._ack_pending = True
        ws._ack_deadline = time.monotonic() - 0.001  # already passed

        ws._handle_binary_frame(_market_status_frame())

        assert ws._ack_pending is False
        assert ws.pending_message_count == 0
        msg = await asyncio.wait_for(ws._message_queue.get(), timeout=1.0)
        await ws.close()
        return msg

    msg = asyncio.run(run())
    assert msg.type == "market_status"  # delivered successfully, not stuck withheld


def test_dual_feed_same_instrument_both_delivered_during_ack_wait(monkeypatch):
    """Subscribing the same instrument to two different feed levels (e.g.
    touch line + full depth) must not let one overwrite the other in the
    withholding map -- both are distinct data, not interchangeable prices
    (see review finding #1). A market-status event sharing the same
    exchange (empty instrument_token) must also survive independently and
    never be collapsed by 'latest wins' with a later status change."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()

        ws._ack_pending = True
        ws._ack_deadline = time.monotonic() + 5.0

        # Same instrument (nse_cm|11536), two different feed types.
        ws._handle_binary_frame(_mini_frame(11536, 150050))  # scrip_lite
        ws._handle_binary_frame(_depth_frame(11536, level=4))  # scrip (touch line)
        assert ws.pending_message_count == 2  # distinct keys, neither overwritten

        # A market-open event, then a market-close event -- both must be
        # kept, not collapsed into just the close.
        open_frame = struct.Struct("<HHbBBBB").pack(HEADER_SIZE, 6511, 1, 0, 0, 0, 0)
        close_frame = struct.Struct("<HHbBBBB").pack(HEADER_SIZE, 6521, 1, 0, 0, 0, 0)
        ws._handle_binary_frame(open_frame)
        ws._handle_binary_frame(close_frame)

        # Events are delivered immediately (never withheld), so both should
        # already be in the queue; the two price/depth messages are still
        # parked awaiting the ack.
        assert ws.pending_message_count == 2
        delivered_types = set()
        for _ in range(2):
            msg = await asyncio.wait_for(ws._message_queue.get(), timeout=1.0)
            delivered_types.add((msg.type, msg.status))

        ack = json.dumps({
            "message_code": 1109,
            "trading_symbols": {
                "nse_cm|11536": "RELIANCE-EQ",
            },
        })
        ws._handle_text_frame(ack)
        assert ws.pending_message_count == 0

        remaining = []
        for _ in range(2):
            remaining.append(await asyncio.wait_for(ws._message_queue.get(), timeout=1.0))

        await ws.close()
        return delivered_types, remaining

    delivered_types, remaining = asyncio.run(run())
    assert delivered_types == {
        ("market_status", "Market open"),
        ("market_status", "Market closed"),
    }
    remaining_types = {msg.type for msg in remaining}
    assert remaining_types == {"scrip", "scrip_lite"}
    assert all(msg.trading_symbol == "RELIANCE-EQ" for msg in remaining)


def test_overlapping_subscribes_second_batch_not_released_by_first_ack(monkeypatch):
    """Two subscribe calls in flight at once (e.g. the reconnect path, which
    sends one subscribe per feed intent back-to-back with no wait between
    them) must not have the FIRST ack to arrive release the SECOND,
    not-yet-acknowledged batch's messages -- those would go out with
    trading_symbol=None, which is exactly what withholding exists to
    prevent (see review finding #5)."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()

        # Simulate two subscribe calls in flight before either ack arrives,
        # exactly like _handle_disconnect's resubscribe loop.
        await ws._send_subscribe("subscribeScrips", [WsToken("nse_cm", "11536")])
        await ws._send_subscribe("subscribeScripsLite", [WsToken("nse_cm", "22")])
        assert ws._acks_outstanding == 2

        # A message for the second batch's instrument arrives while both
        # acks are still outstanding.
        ws._handle_binary_frame(_mini_frame(22, 200000))
        assert ws.pending_message_count == 1

        # Only the FIRST ack arrives (for the first subscribe's instrument).
        first_ack = json.dumps({
            "message_code": 1109,
            "trading_symbols": {"nse_cm|11536": "RELIANCE-EQ"},
        })
        ws._handle_text_frame(first_ack)

        # The window must still be open -- one ack is still outstanding, so
        # the second batch's message must NOT have been released yet.
        assert ws._ack_pending is True
        assert ws.pending_message_count == 1

        # The second ack now arrives, resolving the last outstanding one.
        second_ack = json.dumps({
            "message_code": 1109,
            "trading_symbols": {"nse_cm|22": "ACC-EQ"},
        })
        ws._handle_text_frame(second_ack)
        assert ws._ack_pending is False
        assert ws.pending_message_count == 0

        msg = await asyncio.wait_for(ws._message_queue.get(), timeout=1.0)
        await ws.close()
        return msg

    msg = asyncio.run(run())
    # The second batch's message must carry its real symbol, not None.
    assert msg.trading_symbol == "ACC-EQ"


def test_wait_for_subscribe_ack_timeout_keeps_window_open_if_others_outstanding(
    monkeypatch,
):
    """If one subscribe's own wait times out but another subscribe's ack is
    still outstanding, the withholding window must stay open -- only the
    LAST outstanding ack (received or individually timed out) may end it."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed", ack_wait_timeout=0.02)
        await ws.connect()

        # Two subscribes in flight; neither ack will ever arrive.
        await ws._send_subscribe("subscribeScrips", [WsToken("nse_cm", "11536")])
        await ws._send_subscribe("subscribeScripsLite", [WsToken("nse_cm", "22")])
        assert ws._acks_outstanding == 2

        # Only ONE of the two waits resolves (times out) here.
        await ws._wait_for_subscribe_ack()
        assert ws._acks_outstanding == 1
        # One ack is still outstanding -- the window must remain open.
        assert ws._ack_pending is True

        # The second (and last) wait times out too, now ending the window.
        await ws._wait_for_subscribe_ack()
        assert ws._acks_outstanding == 0
        assert ws._ack_pending is False

        await ws.close()

    asyncio.run(run())


def test_unsubscribe_removes_trading_symbol_entry(monkeypatch):
    """Unsubscribing a token drops its entry from the trading-symbol map."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK, _SUBSCRIBE_ACK])
        _patch_connect(monkeypatch, fake)
        ws = SFeedWebSocket(url="wss://fake/feed")
        await ws.connect()

        tok = WsToken("nse_cm", "2885")
        await ws.subscribe_scrips([tok, WsToken("nse_cm", "22")])
        await asyncio.sleep(0.05)  # consume the ack

        before = ws.trading_symbols
        await ws.unsubscribe_scrips([tok])
        after = ws.trading_symbols
        await ws.close()
        return before, after

    before, after = asyncio.run(run())
    assert "nse_cm|2885" in before
    assert "nse_cm|2885" not in after  # removed on unsubscribe
    assert "nse_cm|22" in after  # still subscribed


def test_unsubscribe_keeps_symbol_when_token_still_on_another_level(monkeypatch):
    """A token subscribed at two levels keeps its symbol until fully unsubscribed."""

    async def run():
        fake = FakeAsyncWS(incoming=[_AUTH_OK, _SUBSCRIBE_ACK])
        _patch_connect(monkeypatch, fake)
        # Only one ack is scripted; the second subscribe's wait-then-give-up
        # should be short so it doesn't slow the test down.
        ws = SFeedWebSocket(url="wss://fake/feed", ack_wait_timeout=0.05)
        await ws.connect()

        tok = WsToken("nse_cm", "2885")
        await ws.subscribe_scrips([tok])
        await ws.subscribe_depth([tok])
        await asyncio.sleep(0.05)

        await ws.unsubscribe_scrips([tok])  # still subscribed via depth
        still_present = "nse_cm|2885" in ws.trading_symbols
        await ws.unsubscribe_depth([tok])  # now fully gone
        gone = "nse_cm|2885" not in ws.trading_symbols
        await ws.close()
        return still_present, gone

    still_present, gone = asyncio.run(run())
    assert still_present is True
    assert gone is True


# ---- reconnect counter / socket leak / close()-during-reconnect ------------
# Regression tests for a customer report (client code V10CT): a reconnect
# that opens a new socket but then fails to re-subscribe (1) reset the
# retry counter anyway, so max_reconnect_attempts was never reached; (2)
# never closed the half-made socket or cancelled its receive task, leaking
# both every attempt (41 open sockets measured in 6 seconds); and (3)
# close() called while a reconnect was in progress could hang or the
# client could reconnect again right after close() returned.


class _SendFailsAfterFirstWS(FakeAsyncWS):
    """A fake socket whose first send() (the auth frame) succeeds but every
    later send() (e.g. a re-subscribe frame) raises."""

    def __init__(self, incoming):
        super().__init__(incoming)
        self._send_count = 0

    async def send(self, data):
        self._send_count += 1
        if self._send_count > 1:
            raise RuntimeError("send broke")
        self.sent.append(data)


def test_reconnect_count_not_reset_when_resubscribe_fails_after_reconnect(monkeypatch):
    """A reconnect that opens a new socket but then fails to re-subscribe
    must still count as a failed attempt. Before the fix, connect() reset
    the counter to 0 on ANY successful socket connect -- even when the
    subsequent re-subscribe then raised -- so max_reconnect_attempts was
    never actually reached and the client retried forever."""

    async def run():
        async def always_connects_but_cant_resubscribe(url, **kwargs):
            return _SendFailsAfterFirstWS(incoming=[_AUTH_OK])

        monkeypatch.setattr(_client_mod.websockets, "connect", always_connects_but_cant_resubscribe)

        ws = SFeedWebSocket(url="wss://fake/feed", reconnect_delay=0, max_reconnect_attempts=3)
        ws._subscriptions = {(WsToken("nse_cm", "11536"), "scrips")}
        ws._reconnect_count = 0
        await asyncio.wait_for(ws._handle_disconnect(), timeout=5.0)
        return ws._reconnect_count, ws._stopped

    count, stopped = asyncio.run(run())
    assert count == 3  # reached the cap -- not stuck resetting to 0 forever
    assert stopped is True


def test_failed_resubscribe_closes_the_abandoned_socket(monkeypatch):
    """A reconnect attempt that opens a new socket but then fails to
    re-subscribe must close that socket (and stop its receive task) before
    trying again. Before the fix, neither was ever cleaned up, leaking one
    socket + one receive task per failed attempt."""

    async def run():
        created = []

        async def always_connects_but_cant_resubscribe(url, **kwargs):
            sock = _SendFailsAfterFirstWS(incoming=[_AUTH_OK])
            created.append(sock)
            return sock

        monkeypatch.setattr(_client_mod.websockets, "connect", always_connects_but_cant_resubscribe)

        ws = SFeedWebSocket(url="wss://fake/feed", reconnect_delay=0, max_reconnect_attempts=3)
        ws._subscriptions = {(WsToken("nse_cm", "11536"), "scrips")}
        ws._reconnect_count = 0
        await asyncio.wait_for(ws._handle_disconnect(), timeout=5.0)
        return created

    created = asyncio.run(run())
    assert len(created) == 3  # one socket per attempt, none reused
    assert all(sock.closed for sock in created)  # every one was torn down, none leaked


def test_cleanup_connection_does_not_cancel_the_currently_running_task():
    """_cleanup_connection() must never cancel (and then await) the task
    that is currently executing it -- that would deadlock.

    The timeout below wraps the *whole* run() coroutine, not the inner
    `ws._cleanup_connection()` call directly: asyncio.wait_for() always
    schedules a bare coroutine argument as its own new Task (see
    asyncio.ensure_future), so wrapping just the inner call would make
    `asyncio.current_task()` inside _cleanup_connection() resolve to that
    wrapper task instead of the one `ws._receive_task` was set to --
    defeating the self-cancel guard this test exists to verify (and, as
    a regression confirmed in CI on Python 3.10, actually cancelling the
    *outer* test task instead, failing the test for an unrelated reason).
    """

    async def run():
        ws = SFeedWebSocket(url="wss://fake/feed")
        fake = FakeAsyncWS(incoming=[])
        ws._ws = fake
        ws._receive_task = asyncio.current_task()  # pretend this IS the receive task
        await ws._cleanup_connection()  # must not hang (self-cancel guard)
        return ws._receive_task, fake.closed

    receive_task, closed = asyncio.run(asyncio.wait_for(run(), timeout=1.0))
    assert receive_task is not None  # left alone -- it's still "running" (us)
    assert closed is True  # the socket is still closed regardless


def test_close_during_resubscribe_stops_reconnect_and_does_not_reconnect_again(monkeypatch):
    """Calling close() while an automatic reconnect's re-subscribe step is
    still in flight must stop that reconnect for good -- not hang, and not
    let it reconnect again right after close() returns."""
    import websockets

    async def run():
        class ClosingWS(FakeAsyncWS):
            async def recv(self):
                if self._incoming:
                    return self._incoming.pop(0)
                raise websockets.exceptions.ConnectionClosed(None, None)

        sockets_created = []

        async def fake_connect(url, **kwargs):
            # Only the first socket drops (triggering the one reconnect
            # cycle under test); the reconnected socket is healthy and
            # just idles after auth, same pattern as
            # test_reconnect_resubscribes above -- otherwise every
            # reconnect's receive task would immediately see
            # ConnectionClosed again too and cascade into an unrelated
            # reconnect storm.
            if not sockets_created:
                sock = ClosingWS(incoming=[_AUTH_OK])
            else:
                sock = FakeAsyncWS(incoming=[_AUTH_OK])
            sockets_created.append(sock)
            return sock

        monkeypatch.setattr(_client_mod.websockets, "connect", fake_connect)

        ws = SFeedWebSocket(url="wss://fake/feed", reconnect_delay=0, max_reconnect_attempts=10)
        await ws.connect()
        ws._subscriptions = {(WsToken("nse_cm", "11536"), "scrips")}

        # Make the re-subscribe step itself slow, so there's a real window
        # where the socket has already reconnected (a NEW receive task is
        # already running, self._receive_task no longer the task driving
        # _handle_disconnect) but the re-subscribe is still in flight when
        # close() is called.
        real_send_subscribe = ws._send_subscribe

        async def slow_send_subscribe(event, tokens):
            await asyncio.sleep(0.2)
            await real_send_subscribe(event, tokens)

        ws._send_subscribe = slow_send_subscribe

        # Let the receive loop hit ConnectionClosed, reconnect (fast), and
        # enter the (now slow) re-subscribe step.
        await asyncio.sleep(0.05)

        await asyncio.wait_for(ws.close(), timeout=2.0)  # must not hang
        sockets_at_close = len(sockets_created)

        # Give any surviving background task a chance to misbehave before
        # asserting it didn't.
        await asyncio.sleep(0.5)
        return (
            sockets_at_close,
            len(sockets_created),
            ws._stopped,
            ws.is_connected,
            sockets_created[1].closed,
        )

    sockets_at_close, sockets_after_wait, stopped, connected, reconnected_socket_closed = (
        asyncio.run(run())
    )
    assert sockets_after_wait == sockets_at_close  # no further reconnect attempt after close()
    assert stopped is True
    assert connected is False
    assert reconnected_socket_closed is True  # the reconnected socket was torn down, not leaked


def test_close_cancels_a_still_running_disconnect_task_deterministically():
    """close() must cancel self._disconnect_task and wait for it when it's
    still running elsewhere (not done, not the task calling close()).

    test_close_during_resubscribe_stops_reconnect_and_does_not_reconnect_again
    above exercises this through a real reconnect race, which depends on
    _handle_disconnect()'s re-subscribe step still being in flight at the
    exact moment close() runs -- timing-sensitive enough that a slower/
    busier machine can let that task finish on its own first, skipping the
    cancel path. This test instead pins _disconnect_task to a task that
    only ever completes via cancellation, so the cancel-and-await branch is
    hit every run regardless of scheduling."""

    async def run():
        ws = SFeedWebSocket(url="wss://fake/feed")
        ws._connected = True

        cancelled = asyncio.Event()

        async def fake_reconnect_in_progress():
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        ws._disconnect_task = asyncio.create_task(fake_reconnect_in_progress())
        await asyncio.sleep(0)  # let it actually start running before close()

        await asyncio.wait_for(ws.close(), timeout=2.0)
        return cancelled.is_set(), ws._disconnect_task.cancelled()

    task_was_cancelled, task_reports_cancelled = asyncio.run(run())
    assert task_was_cancelled is True
    assert task_reports_cancelled is True
