"""Tests for lstup_time normalization (see neo_api_client/services/quotes.py).

Background: the quotes API documents lstup_time as an epoch-seconds
string, but for some instruments the backend instead sends a JavaScript
Date.toString() string -- including the exchange's 1900 "blank"
placeholder date for an instrument that's never had an update. Values
here are the exact ones reported against a live nse_fo contract.
"""

import calendar

from neo_api_client.services import quotes as _quotes_mod
from neo_api_client.services.quotes import QuotesAPI, _normalize_lstup_time

# ---- _normalize_lstup_time() unit tests -------------------------------------


def test_lstup_time_js_date_cash_segment_converts_to_epoch():
    # Exactly midnight UTC -- the backend note in the issue is that this
    # particular value only carries a date, not a real time of day.
    assert (
        _normalize_lstup_time("Fri Oct 30 2026 05:30:00 GMT+0530 (India Standard Time)")
        == "1793318400"
    )


def test_lstup_time_1900_placeholder_normalizes_to_zero():
    assert _normalize_lstup_time("Mon Jan 01 1900 05:21:10 GMT+0521 (India Standard Time)") == "0"


def test_lstup_time_epoch_string_passes_through_unchanged():
    assert _normalize_lstup_time("1782374657") == "1782374657"


def test_lstup_time_zero_string_passes_through_unchanged():
    assert _normalize_lstup_time("0") == "0"


def test_lstup_time_negative_epoch_string_normalizes_to_zero():
    assert _normalize_lstup_time("-5") == "0"


def test_lstup_time_none_passes_through_unchanged():
    assert _normalize_lstup_time(None) is None


def test_lstup_time_int_input_normalizes_like_its_string_form():
    assert _normalize_lstup_time(1782374657) == "1782374657"
    assert _normalize_lstup_time(-5) == "0"


def test_lstup_time_unrecognized_string_passes_through_and_logs(monkeypatch):
    warnings = []
    monkeypatch.setattr(
        _quotes_mod.logger, "warning", lambda event, **kw: warnings.append((event, kw))
    )

    assert _normalize_lstup_time("not a timestamp at all") == "not a timestamp at all"

    assert len(warnings) == 1
    event, kw = warnings[0]
    assert event == "quotes_lstup_time_unrecognized"
    assert kw["value"] == "not a timestamp at all"


def test_lstup_time_js_date_with_negative_gmt_offset():
    # West-of-UTC offset -- local time is *behind* UTC, so UTC = local +
    # |offset| here, the opposite direction from the +0530/+0521 cases
    # above. "Wed Jan 01 2025 00:00:00 GMT-0500" is 2025-01-01 05:00:00 UTC.
    assert (
        _normalize_lstup_time("Wed Jan 01 2025 00:00:00 GMT-0500 (Eastern Standard Time)")
        == "1735707600"
    )


def test_lstup_time_js_date_parses_every_month_abbreviation():
    # Guards the full _MONTH_ABBR_TO_NUM table, not just Jan/Oct used
    # elsewhere in this file.
    for month_str, month_num in [
        ("Jan", 1),
        ("Feb", 2),
        ("Mar", 3),
        ("Apr", 4),
        ("May", 5),
        ("Jun", 6),
        ("Jul", 7),
        ("Aug", 8),
        ("Sep", 9),
        ("Oct", 10),
        ("Nov", 11),
        ("Dec", 12),
    ]:
        raw = f"Mon {month_str} 15 2026 12:00:00 GMT+0000 (Greenwich Mean Time)"
        expected = str(calendar.timegm((2026, month_num, 15, 12, 0, 0, 0, 0, 0)))
        assert _normalize_lstup_time(raw) == expected


def test_lstup_time_malformed_js_date_like_string_passes_through_and_logs(monkeypatch):
    # Has the "GMT" marker but a garbled offset -- must not raise, and
    # must be treated the same as any other unrecognized shape.
    warnings = []
    monkeypatch.setattr(
        _quotes_mod.logger, "warning", lambda event, **kw: warnings.append((event, kw))
    )

    raw = "Mon Jan 01 1900 05:21:10 GMT (India Standard Time)"
    assert _normalize_lstup_time(raw) == raw
    assert len(warnings) == 1


# ---- get_quotes() integration -----------------------------------------------


def _quotes_url(api_client, neo_symbols="nse_fo|127150", quote_type="all"):
    return api_client.configuration.get_url_details("quotes_neo_symbol").format(
        neo_symbols=neo_symbols,
        quote_type=quote_type,
    )


def test_get_quotes_normalizes_1900_placeholder_in_response(requests_mock, api_client):
    quote = {
        "exchange_token": "127150",
        "display_symbol": "SBIN26NOV960CE",
        "exchange": "nse_fo",
        "lstup_time": "Mon Jan 01 1900 05:21:10 GMT+0521 (India Standard Time)",
        "ltp": "27.65",
    }
    requests_mock.get(_quotes_url(api_client), json=[quote])

    response = QuotesAPI(api_client).get_quotes(
        instrument_tokens=[{"exchange_segment": "nse_fo", "instrument_token": "127150"}]
    )

    assert response[0]["lstup_time"] == "0"
    # Every other field is untouched.
    assert response[0]["ltp"] == "27.65"
    assert response[0]["display_symbol"] == "SBIN26NOV960CE"


def test_get_quotes_normalizes_js_date_in_response(requests_mock, api_client):
    quote = {
        "exchange_token": "1333",
        "display_symbol": "HDFCBANK-EQ",
        "exchange": "nse_cm",
        "lstup_time": "Fri Oct 30 2026 05:30:00 GMT+0530 (India Standard Time)",
        "ltp": "801.60",
    }
    requests_mock.get(_quotes_url(api_client, neo_symbols="nse_cm|1333"), json=[quote])

    response = QuotesAPI(api_client).get_quotes(
        instrument_tokens=[{"exchange_segment": "nse_cm", "instrument_token": "1333"}]
    )

    assert response[0]["lstup_time"] == "1793318400"


def test_get_quotes_leaves_epoch_lstup_time_unchanged_in_response(requests_mock, api_client):
    quote = {"exchange_token": "1333", "lstup_time": "1782374657", "ltp": "801.60"}
    requests_mock.get(_quotes_url(api_client, neo_symbols="nse_cm|1333"), json=[quote])

    response = QuotesAPI(api_client).get_quotes(
        instrument_tokens=[{"exchange_segment": "nse_cm", "instrument_token": "1333"}]
    )

    assert response[0]["lstup_time"] == "1782374657"


def test_get_quotes_quote_without_lstup_time_key_is_unaffected(requests_mock, api_client):
    quote = {"exchange_token": "1333", "ltp": "801.60"}
    requests_mock.get(_quotes_url(api_client, neo_symbols="nse_cm|1333"), json=[quote])

    response = QuotesAPI(api_client).get_quotes(
        instrument_tokens=[{"exchange_segment": "nse_cm", "instrument_token": "1333"}]
    )

    assert "lstup_time" not in response[0]
    assert response[0]["ltp"] == "801.60"


def test_get_quotes_normalizes_lstup_time_independently_per_quote(requests_mock, api_client):
    quotes = [
        {
            "exchange_token": "1333",
            "lstup_time": "Mon Jan 01 1900 05:21:10 GMT+0521 (India Standard Time)",
        },
        {"exchange_token": "19084", "lstup_time": "1782374657"},
    ]
    requests_mock.get(_quotes_url(api_client, neo_symbols="nse_cm|1333,nse_cm|19084"), json=quotes)

    response = QuotesAPI(api_client).get_quotes(
        instrument_tokens=[
            {"exchange_segment": "nse_cm", "instrument_token": "1333"},
            {"exchange_segment": "nse_cm", "instrument_token": "19084"},
        ]
    )

    assert response[0]["lstup_time"] == "0"
    assert response[1]["lstup_time"] == "1782374657"
