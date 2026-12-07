import calendar
import re
import urllib.parse
from json import JSONDecodeError

from neo_api_client.logger import get_logger
from neo_api_client.rest import rate_limit_headers

logger = get_logger(__name__)

# The backend documents lstup_time as an epoch-seconds string, but for some
# instruments it instead sends a JavaScript Date.toString() string, e.g.
# "Fri Oct 30 2026 05:30:00 GMT+0530 (India Standard Time)" -- reported
# against a never-updated F&O contract, which gets the exchange's "blank"
# placeholder date (1900-01-01) instead. _LSTUP_TIME_JS_DATE_RE/
# _MONTH_ABBR_TO_NUM parse that shape explicitly (not via time.strptime's
# %a/%b, which are locale-dependent) so _normalize_lstup_time below can
# convert it to the same epoch-seconds convention as the documented case.
_LSTUP_TIME_JS_DATE_RE = re.compile(
    r"^\w{3} (?P<mon>\w{3}) (?P<day>\d{2}) (?P<year>\d{4}) "
    r"(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2}) "
    r"GMT(?P<tz_sign>[+-])(?P<tz_hour>\d{2})(?P<tz_minute>\d{2})"
)
_MONTH_ABBR_TO_NUM = {
    "Jan": 1,
    "Feb": 2,
    "Mar": 3,
    "Apr": 4,
    "May": 5,
    "Jun": 6,
    "Jul": 7,
    "Aug": 8,
    "Sep": 9,
    "Oct": 10,
    "Nov": 11,
    "Dec": 12,
}


def _normalize_lstup_time(raw):
    """Normalize a quote's lstup_time to an epoch-seconds string.

    - An epoch-seconds string (the documented shape) passes through
      unchanged, except a negative one (see below).
    - A JS Date.toString() string is parsed and converted to epoch
      seconds.
    - A negative epoch -- including the exchange's 1900 "blank"
      placeholder for a never-updated instrument, which converts to a
      large negative epoch -- normalizes to "0", the same convention
      SFeed's last_update_time already uses for the same "no value yet"
      case (see websocket/feed/protocol.py).
    - Anything else is passed through unchanged and logged, so an
      unanticipated backend shape is visible rather than silently wrong.
    """
    if raw is None:
        return raw

    raw_str = str(raw)

    if re.fullmatch(r"-?\d+", raw_str):
        return "0" if int(raw_str) < 0 else raw_str

    match = _LSTUP_TIME_JS_DATE_RE.match(raw_str)
    month = _MONTH_ABBR_TO_NUM.get(match["mon"]) if match else None
    if month is None:
        logger.warning("quotes_lstup_time_unrecognized", value=raw_str)
        return raw

    offset_seconds = int(match["tz_hour"]) * 3600 + int(match["tz_minute"]) * 60
    if match["tz_sign"] == "-":
        offset_seconds = -offset_seconds

    local_epoch = calendar.timegm((
        int(match["year"]),
        month,
        int(match["day"]),
        int(match["hour"]),
        int(match["minute"]),
        int(match["second"]),
        0,
        0,
        0,
    ))
    epoch = local_epoch - offset_seconds

    return "0" if epoch < 0 else str(epoch)


class QuotesAPI:
    def __init__(self, api_client):
        self.api_client = api_client
        self.rest_client = api_client.rest_client

    def get_quotes(self, instrument_tokens=None, quote_type=None):
        if not quote_type:
            quote_type = "all"

        neo_symbol_str = ",".join(
            f"{item['exchange_segment']}|{item['instrument_token']}" for item in instrument_tokens
        )

        # The REST API expects the "|" and "," delimiters between multiple
        # exchange_segment|instrument_token pairs to stay literal in the path
        # segment (e.g. .../neosymbol/nse_cm|1333,nse_cm|19084/all); only
        # encode any other characters.
        encoded_neo_symbol_str = urllib.parse.quote(neo_symbol_str, safe="|,")

        header_params = {
            "Authorization": self.api_client.configuration.consumer_key,
            "Content-Type": "application/x-www-form-urlencoded",
        }

        URL = self.api_client.configuration.get_url_details("quotes_neo_symbol")
        URL = URL.format(
            neo_symbols=encoded_neo_symbol_str,
            quote_type=quote_type,
        )

        quotes = self.rest_client.request(
            url=URL,
            method="GET",
            headers=header_params,
        )

        try:
            body = quotes.json()
            limit_headers = rate_limit_headers(quotes)
            if limit_headers and isinstance(body, dict):
                body["rateLimit"] = limit_headers

            # The shared REST client's own request/response log (INFO level)
            # size-caps large bodies to a truncated preview, which can hide
            # per-quote fields (e.g. lstup_time) in a multi-instrument batch.
            # Log them explicitly here instead, uncapped: a compact per-quote
            # summary at INFO (small enough to never need truncating), and
            # the full raw response at DEBUG for deeper investigation (e.g.
            # diagnosing an unexpected lstup_time value from the backend).
            quotes_list = body if isinstance(body, list) else None
            if quotes_list is not None:
                logger.info(
                    "quotes_received",
                    count=len(quotes_list),
                    quotes=[
                        {
                            "exchange_token": q.get("exchange_token"),
                            "display_symbol": q.get("display_symbol"),
                            "exchange": q.get("exchange"),
                            "ltp": q.get("ltp"),
                            "lstup_time": q.get("lstup_time"),
                        }
                        for q in quotes_list
                        if isinstance(q, dict)
                    ],
                )
            logger.debug("quotes_response_raw", response=body)

            # Build a normalized *copy* rather than mutating body/
            # quotes_list in place -- those objects were just handed to
            # the log calls above, and some logging sinks (e.g. ones that
            # queue/format records lazily) only read object contents
            # later, so an in-place mutation here could retroactively
            # change what the logs end up showing.
            if quotes_list is not None:
                body = [
                    {**q, "lstup_time": _normalize_lstup_time(q["lstup_time"])}
                    if isinstance(q, dict) and "lstup_time" in q
                    else q
                    for q in quotes_list
                ]

            return body

        except JSONDecodeError as e:
            return {
                "Error": "Unexpected response format",
                "Exception": str(e),
                "StatusCode": getattr(quotes, "status_code", None),
                "ContentType": quotes.headers.get("Content-Type"),
                "ResponseText": quotes.text[:5000],
                "RequestURL": URL,
            }
