import io
import json

import pandas as pd
import urllib3

from neo_api_client.exceptions import ApiException
from neo_api_client.utils import scrip_cache

try:
    from neo_api_client import __version__
except ImportError:  # pragma: no cover - fallback when version metadata is unavailable
    __version__ = "unknown"


class ScripSearch:
    def __init__(self, api_client):
        self.api_client = api_client
        self.rest_client = api_client.rest_client

    def scrip_search(
        self, symbol, exchange_segment, expiry, option_type, strike_price, ignore_50multiple
    ):
        header_params = {
            "Authorization": self.api_client.configuration.consumer_key,
            "Content-Type": "application/x-www-form-urlencoded",
        }

        try:
            if exchange_segment is not None:
                csv_content = scrip_cache.read_csv(exchange_segment)
                if csv_content is None:
                    URL = self.api_client.configuration.get_url_details("scrip_master")
                    scrip_report = self.rest_client.request(
                        url=URL, method="GET", headers=header_params
                    )
                    if scrip_report.status_code != 200:
                        return scrip_report.json()

                    data = scrip_report.json()["data"]
                    exchange_segment_csv = [
                        file
                        for file in data["filesPaths"]
                        if exchange_segment.lower() in file.lower()
                    ]

                    # This CSV download is a separate, unauthenticated request
                    # straight to the file URL -- not routed through the
                    # shared rest_client, so it doesn't inherit its
                    # client-level User-Agent. Set it explicitly so this
                    # traffic is attributable as SDK traffic server-side,
                    # instead of urllib3's own default.
                    raw = urllib3.request(
                        "GET",
                        exchange_segment_csv[0],
                        timeout=30,
                        redirect=True,
                        headers={"User-Agent": f"NeoSDK-Python/{__version__}"},
                    )
                    if raw.status >= 400:
                        raise urllib3.exceptions.HTTPError(
                            f"{raw.status} error fetching {exchange_segment_csv[0]}"
                        )
                    csv_content = raw.data
                    # Cache today's CSV so repeat searches on the same day
                    # reuse it instead of re-downloading; TTL expires at
                    # midnight (see neo_api_client.utils.scrip_cache).
                    scrip_cache.write_csv(exchange_segment, csv_content)

                df = pd.read_csv(
                    io.BytesIO(csv_content),
                    low_memory=False,
                )

                df = df.rename(columns=lambda x: x.strip())
                if (
                    expiry
                    and strike_price
                    and not exchange_segment.endswith("fo")
                    and exchange_segment != "mcx"
                ):
                    return {
                        "error": [
                            {
                                "code": "10300",
                                "message": "The given segment doesn't have expire and strike price",
                            }
                        ]
                    }

                if exchange_segment.endswith("fo") or exchange_segment in ("mcx", "nse_com"):
                    # readableExpiryDate (e.g. "25-JAN-2027") is the backend's
                    # own pre-formatted expiry date. It replaces deriving the
                    # date from the raw pExpiryDate epoch-seconds value, which
                    # needed segment-specific offset hacks in the past (e.g.
                    # nse_com's now-removed +315511200s/~10-year adjustment)
                    # due to inconsistent epoch encoding across segments.
                    df["pExpiryDate"] = pd.to_datetime(
                        df["readableExpiryDate"], format="%d-%b-%Y"
                    ).dt.strftime("%d%b%Y")

                if symbol != "":
                    mask = df["pSymbolName"].str.lower().str.strip().str.contains(symbol)
                    df = df[mask]

                if option_type:
                    option_type = str(option_type).lower()
                    # "fut" is a Python-SDK-only alias: futures contracts in
                    # the *_fo.csv scrip-master files carry "XX" (not "CE"/
                    # "PE") in pOptionType, so map the friendlier "FUT" to
                    # the wire value "xx" (already lowercased above) before
                    # filtering.
                    option_type = [
                        "xx" if part == "fut" else part for part in option_type.split(",")
                    ]
                    df["pOptionType"] = df["pOptionType"].str.lower()
                    mask = df["pOptionType"].isin(option_type)
                    df = df[mask]

                if expiry:
                    list_expiry = expiry.split("-")
                    if len(list_expiry) > 2:
                        error = {
                            "error": [
                                {
                                    "message": "Format of expiry date is not proper. Kindly pass DDMMYYYY(01MAY2023)"
                                }
                            ]
                        }
                        return error
                    elif len(list_expiry) == 2:
                        df["pExpiryDate"] = pd.to_datetime(df["pExpiryDate"], format="%d%b%Y")
                        df = df[
                            (df["pExpiryDate"] >= pd.to_datetime(list_expiry[0]))
                            & (df["pExpiryDate"] <= pd.to_datetime(list_expiry[1]))
                        ]
                        df["pExpiryDate"] = df["pExpiryDate"].dt.strftime("%d%b%Y")
                    else:
                        df["pExpiryDate"] = pd.to_datetime(df["pExpiryDate"], format="%d%b%Y")
                        df = df[df["pExpiryDate"] == pd.to_datetime(list_expiry[0])]
                        df["pExpiryDate"] = df["pExpiryDate"].dt.strftime("%d%b%Y")

                if strike_price:
                    df["dStrikePrice;"] = df["dStrikePrice;"].astype(float)
                    if ">" in strike_price:
                        strike_price = strike_price.split(">")
                        min_strike_price = float(str(strike_price[1]) + "00.0")
                        df = df[df["dStrikePrice;"] >= min_strike_price]
                    elif "<" in strike_price:
                        strike_price = strike_price.split("<")
                        max_strike_price = float(str(strike_price[1]) + "00.0")
                        df = df[df["dStrikePrice;"] <= max_strike_price]
                    else:
                        list_strike_price = strike_price.split("-")
                        if len(list_strike_price) == 2:
                            min_strike_price, max_strike_price = (
                                float(list_strike_price[0]) * 100,
                                float(list_strike_price[1]) * 100,
                            )
                            if min_strike_price > max_strike_price:
                                error = {
                                    "error": [
                                        {
                                            "code": "10300",
                                            "message": "The minimum strike price should be less than "
                                            "the maximum strike price.",
                                        }
                                    ]
                                }
                                return error
                            else:
                                df = df[
                                    (df["dStrikePrice;"] >= min_strike_price)
                                    & (df["dStrikePrice;"] <= max_strike_price)
                                ]
                        elif len(list_strike_price) == 1:
                            if (float(list_strike_price[0]) * 100) <= 0:
                                error = {
                                    "error": [
                                        {
                                            "message": "Strike price cannot be less than 0. Please provide a valid "
                                            "value."
                                        }
                                    ]
                                }
                                return error
                            else:
                                df = df[df["dStrikePrice;"] == float(list_strike_price[0]) * 100]
                        else:
                            error = {
                                "error": [
                                    {
                                        "code": "10300",
                                        "message": "Strike price should be in the format of "
                                        "min_value-max_value or only one value.",
                                    }
                                ]
                            }
                            return error

                df = df.dropna(how="all")
                if len(df) > 0:
                    df = df.sort_values("dStrikePrice;", ascending=True)  # Add sorting step here
                    df = df.to_json(orient="records")
                    df = json.loads(df)
                    return df
                else:
                    return {
                        "message": "No data found with the given search information."
                        "Please try with other combinations."
                    }

        except ApiException as ex:
            return {"error": ex}
