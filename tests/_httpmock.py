"""A small ``requests_mock``-compatible shim backed by a direct monkeypatch
of ``urllib3.PoolManager.request``/``urllib3.request``. This shim presents
the subset of the ``requests_mock`` API the test-suite relies on --
``.get/.post/.put/.delete(url, json=, text=, status_code=, reason=)`` plus
``.last_request`` -- on top of urllib3, so the SDK's rest.py/scrip_search.py
can be tested without hitting the network.
"""

import json as _json
from http.client import responses as _HTTP_REASON_PHRASES
from urllib.parse import parse_qsl, urlsplit

import urllib3


class _Urllib3RecordedRequest:
    """A ``requests_mock``-style view over a recorded urllib3 call."""

    def __init__(self, method: str, url: str, headers, body: bytes | None):
        self._method = method
        self._url = url
        # Case-insensitive, like real HTTP header semantics -- callers do
        # e.g. .get("authorization").
        self._headers = urllib3.HTTPHeaderDict(headers or {})
        self._body = body or b""

    @property
    def headers(self):
        return self._headers

    @property
    def url(self):
        return self._url

    @property
    def text(self):
        return self._body.decode("utf-8", errors="replace")

    @property
    def json(self):
        return _json.loads(self._body or b"null")

    @property
    def query(self):
        return dict(parse_qsl(urlsplit(self._url).query))


def _base_url(url: str) -> str:
    """scheme://host/path, ignoring query string -- mirrors requests_mock's
    default matching behavior (query params don't affect route matching)."""
    return urlsplit(url)._replace(query="", fragment="").geturl()


class _Urllib3Route:
    """Per-route call tracking -- lets tests key off a specific registered
    route's ``.call_count``/``.called``, not just the mock as a whole."""

    def __init__(self):
        self.calls: list[_Urllib3RecordedRequest] = []

    @property
    def call_count(self) -> int:
        return len(self.calls)

    @property
    def called(self) -> bool:
        return len(self.calls) > 0


class Urllib3Mock:
    """Mimics the subset of ``requests_mock.Mocker`` used by the test-suite,
    backed by a direct monkeypatch of ``urllib3.PoolManager.request`` and
    ``urllib3.request`` -- the two call sites rest.py/scrip_search.py use.

    There's no general-purpose ``requests_mock``-for-urllib3 library to lean
    on here (``responses`` only patches ``requests``' own HTTPAdapter, which
    this SDK doesn't go through), so this patches the two urllib3 entry
    points directly -- deliberately small since that's exactly the surface
    rest.py/scrip_search.py call.
    """

    def __init__(self):
        self._routes: dict[tuple[str, str], tuple[object, _Urllib3Route]] = {}
        self._recorded: list[_Urllib3RecordedRequest] = []
        self._orig_pm_request = None
        self._orig_request_fn = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()
        return False

    def start(self):
        self._recorded = []
        self._orig_pm_request = urllib3.PoolManager.request
        self._orig_request_fn = urllib3.request

        mock = self

        def fake_pm_request(pm_self, method, url, *args, **kwargs):  # noqa: ARG001
            return mock._dispatch(method, url, kwargs)

        def fake_request_fn(method, url, *args, **kwargs):
            return mock._dispatch(method, url, kwargs)

        urllib3.PoolManager.request = fake_pm_request
        urllib3.request = fake_request_fn

    def stop(self):
        if self._orig_pm_request is not None:
            urllib3.PoolManager.request = self._orig_pm_request
        if self._orig_request_fn is not None:
            urllib3.request = self._orig_request_fn

    def _dispatch(self, method: str, url: str, kwargs: dict):
        method = method.upper()
        headers = kwargs.get("headers") or {}
        body = kwargs.get("body")
        recorded = _Urllib3RecordedRequest(method, url, dict(headers), body)
        self._recorded.append(recorded)

        entry = self._routes.get((method, _base_url(url)))
        if entry is None:
            raise urllib3.exceptions.HTTPError(
                f"Urllib3Mock: no route registered for {method} {url}"
            )
        handler, route = entry
        route.calls.append(recorded)
        return handler()

    def _register(
        self,
        method,
        url,
        *,
        json=None,
        text=None,
        status_code=200,
        reason=None,
        content=None,
        headers=None,
        exc=None,
    ):
        key = (method.upper(), _base_url(url))
        # Re-registering the same method+url reuses the existing route (and
        # its accumulated call history) and just updates what it returns.
        existing = self._routes.get(key)
        route = existing[1] if existing is not None else _Urllib3Route()

        if exc is not None:
            side_effect = exc if isinstance(exc, BaseException) else exc()
            if not isinstance(side_effect, urllib3.exceptions.HTTPError):
                side_effect = urllib3.exceptions.HTTPError(str(side_effect))

            def _raise(side_effect=side_effect):
                raise side_effect

            self._routes[key] = (_raise, route)
            return route

        if json is not None:
            resp_body = _json.dumps(json).encode("utf-8")
        elif text is not None:
            resp_body = text.encode("utf-8")
        elif content is not None:
            resp_body = content if isinstance(content, bytes) else content.encode("utf-8")
        else:
            resp_body = b""

        resp_headers = dict(headers or {})
        resp_reason = reason or _HTTP_REASON_PHRASES.get(status_code, "")

        def _build(
            resp_body=resp_body,
            status_code=status_code,
            resp_reason=resp_reason,
            resp_headers=resp_headers,
        ):
            return urllib3.HTTPResponse(
                body=resp_body,
                status=status_code,
                reason=resp_reason,
                headers=resp_headers,
                preload_content=True,
            )

        self._routes[key] = (_build, route)
        return route

    def get(self, url, **kwargs):
        return self._register("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._register("POST", url, **kwargs)

    def put(self, url, **kwargs):
        return self._register("PUT", url, **kwargs)

    def delete(self, url, **kwargs):
        return self._register("DELETE", url, **kwargs)

    def patch(self, url, **kwargs):
        return self._register("PATCH", url, **kwargs)

    def options(self, url, **kwargs):
        return self._register("OPTIONS", url, **kwargs)

    def head(self, url, **kwargs):
        return self._register("HEAD", url, **kwargs)

    @property
    def last_request(self):
        return self._recorded[-1] if self._recorded else None

    @property
    def request_history(self):
        return list(self._recorded)

    @property
    def call_count(self):
        return len(self._recorded)

    @property
    def called(self):
        return len(self._recorded) > 0


def Mocker():
    """``requests_mock.Mocker()``-compatible factory."""
    return Urllib3Mock()
