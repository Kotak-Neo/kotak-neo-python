"""A urllib3-response wrapper exposing the httpx.Response-shaped interface
(`.status_code` / `.json()` / `.headers` / `.text` / `.content` /
`.reason_phrase` / `.is_success`, etc.) that rest.py and services/*.py use.
"""

from __future__ import annotations

import json
from typing import Any

import urllib3


class Urllib3Response:
    """Wraps a urllib3.BaseHTTPResponse to expose httpx.Response's
    interface, for the handful of attributes/methods rest.py and the
    service layer actually use."""

    def __init__(self, raw: urllib3.BaseHTTPResponse) -> None:
        self._raw = raw

    @property
    def status_code(self) -> int:
        return self._raw.status

    @property
    def headers(self) -> urllib3.HTTPHeaderDict:
        return self._raw.headers

    @property
    def content(self) -> bytes:
        # urllib3's own .data can be None for a genuinely empty body
        # (e.g. HEAD responses, or a response built with body=b"" rather
        # than read from a real connection) -- httpx.Response.content is
        # always bytes, so normalize here to match.
        return self._raw.data or b""

    @property
    def text(self) -> str:
        charset = "utf-8"
        content_type = self._raw.headers.get("Content-Type", "")
        if "charset=" in content_type:
            charset = content_type.split("charset=", 1)[1].split(";", 1)[0].strip() or "utf-8"
        return self.content.decode(charset, errors="replace")

    @property
    def reason_phrase(self) -> str:
        return self._raw.reason or ""

    # Status-range helpers, matching httpx.Response's own definitions --
    # neo_api_client/services/login.py checks `.is_success`.
    @property
    def is_informational(self) -> bool:
        return 100 <= self.status_code < 200

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    @property
    def is_redirect(self) -> bool:
        return 300 <= self.status_code < 400

    @property
    def is_client_error(self) -> bool:
        return 400 <= self.status_code < 500

    @property
    def is_server_error(self) -> bool:
        return 500 <= self.status_code < 600

    @property
    def is_error(self) -> bool:
        return self.is_client_error or self.is_server_error

    def json(self) -> Any:
        return json.loads(self.content.decode("utf-8"))
