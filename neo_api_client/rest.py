import contextlib
import json
import re
import urllib.parse
import uuid
from contextvars import ContextVar
from typing import Any

import urllib3

from neo_api_client.exceptions import ApiException
from neo_api_client.http_compat import Urllib3Response
from neo_api_client.utils.neo_utility import NeoUtility

try:
    from neo_api_client import __version__
except ImportError:  # pragma: no cover - fallback when version metadata is unavailable
    __version__ = "unknown"

try:
    from neo_api_client.logger import get_logger, set_environment
    from neo_api_client.rate_limiter import get_rate_limiter

    _ENHANCED_FEATURES = True
except ImportError:  # pragma: no cover - fallback when optional deps are unavailable
    _ENHANCED_FEATURES = False

DEFAULT_TIMEOUT = 30
DEFAULT_POOL_CONNECTIONS = 10
DEFAULT_POOL_MAXSIZE = 20

# Response bodies larger than this get a size-only summary plus a short
# preview in the log (e.g. scrip master downloads, option chains, candle
# arrays), so a single large response can't blow up the rotating log file.
# This only affects what's written to the log -- the body returned to the
# caller (and raised in ApiException) is never truncated.
MAX_LOGGED_BODY_BYTES = 4096

# How much of a truncated body's raw text to keep as a "preview" -- enough to
# see an error envelope's leading fields (e.g. {"status": "ERROR", "fault":
# ...) even when the full body is too big to log in full.
TRUNCATED_BODY_PREVIEW_CHARS = 1000

# Context variable for request correlation
correlation_id_context: ContextVar[str | None] = ContextVar("correlation_id", default=None)

# Rate-limit-related headers the backend Trade APIs send back. Checked
# case-insensitively (urllib3.HTTPHeaderDict already does this). Surfacing
# these gives callers a concrete value to key a backoff off of whenever a
# 429 (or a proactive limit warning on a 200) carries one.
RATE_LIMIT_HEADER_NAMES = (
    "Retry-After",
    "X-RateLimit-Limit",
    "X-RateLimit-Remaining",
    "X-RateLimit-Reset",
)


def rate_limit_headers(response: Urllib3Response) -> dict[str, str]:
    """Any of RATE_LIMIT_HEADER_NAMES present on `response`, keyed by header
    name -- empty if the backend didn't send any of them."""
    return {
        name: response.headers[name] for name in RATE_LIMIT_HEADER_NAMES if name in response.headers
    }


SESSION_EXPIRED_HINT = (
    "Session expired or invalid (HTTP 401). The edit_token/edit_sid (or "
    "view_token/sid) this call used are no longer valid on the backend -- "
    "call totp_login() and totp_validate() again to get a fresh session "
    "before retrying. Retrying with the same session will keep failing."
)


def session_expired_hint(response: Urllib3Response) -> str | None:
    """A clear, actionable hint for a 401 -- distinguishing "your session
    expired, re-authenticate" from a generic auth failure, so callers don't
    mistake it for something else and keep retrying with the same stale
    token (see CHANGELOG -- this was flagged as a real source of sustained
    401 volume)."""
    return SESSION_EXPIRED_HINT if response.status_code == 401 else None


if _ENHANCED_FEATURES:  # pragma: no cover - always true in a valid install
    logger = get_logger(__name__)


class RESTClientObject:
    """Enhanced REST API Client with enterprise features."""

    def __init__(
        self,
        configuration: NeoUtility,
        enable_rate_limiting: bool = False,
        raise_on_error: bool = False,
        pool_manager: urllib3.PoolManager | None = None,
        max_connections: int | None = None,
        max_keepalive_connections: int | None = None,
        timeout: float | None = None,
    ):
        """
        Initialize the API client.

        Parameters
        ----------
        configuration : NeoUtility
            SDK configuration.
        enable_rate_limiting : bool, optional
            Enable rate limiting (default: False for backward compatibility)
        raise_on_error : bool, optional
            Raise exception on HTTP error status codes (400+) (default: False for backward compatibility)
        pool_manager : urllib3.PoolManager, optional
            Custom pool manager for the underlying HTTP transport -- the
            migration hook for deployment architectures that need a
            corporate proxy, mTLS, custom connection pooling, or
            request/response instrumentation. Defaults to a standard
            urllib3.PoolManager when not given. Overrides
            `max_connections`/`max_keepalive_connections`, since a custom
            pool manager owns its own pooling.
        max_connections : int, optional
            Max connections per host pool. Ignored if `pool_manager` is
            given. Default: 20 when not given.
        max_keepalive_connections : int, optional
            Max number of distinct per-host connection pools kept around.
            Ignored if `pool_manager` is given. Default: 10 when not given.
        timeout : float, optional
            Default request timeout in seconds for the underlying
            urllib3.PoolManager. Individual calls to
            `request(..., timeout=...)` still override this per-call.
            Default: 30 seconds when not given.
        """
        self.configuration = configuration
        self._pool_manager = pool_manager
        self._max_connections = max_connections
        self._max_keepalive_connections = max_keepalive_connections
        self._timeout = timeout if timeout is not None else DEFAULT_TIMEOUT
        self.session = self._create_session()
        self.rate_limiter = None
        self.raise_on_error = raise_on_error

        if _ENHANCED_FEATURES:
            host = str(getattr(configuration, "host", "") or "").strip().lower()
            if host:
                set_environment(host)

        if _ENHANCED_FEATURES and enable_rate_limiting:
            self.rate_limiter = get_rate_limiter()
            logger.debug(
                "rest_client_initialized",
                rate_limiting=enable_rate_limiting,
                timeout=self._timeout,
            )

    def _create_session(self) -> urllib3.PoolManager:
        """
        Create the underlying urllib3 pool manager.

        Returns
        -------
        urllib3.PoolManager
            Configured pool manager.
        """
        if self._pool_manager is not None:
            return self._pool_manager

        return urllib3.PoolManager(
            num_pools=self._max_keepalive_connections or DEFAULT_POOL_CONNECTIONS,
            maxsize=self._max_connections or DEFAULT_POOL_MAXSIZE,
            retries=False,
            headers={
                "User-Agent": f"NeoSDK-Python/{__version__}",
                "Accept": "application/json",
                "Accept-Encoding": "gzip, deflate",
            },
        )

    def _send_request(
        self,
        method: str,
        url: str,
        headers: dict,
        query_params: dict | None,
        body_mode: str | None,
        json_body_str: str | None,
        form_fields: dict | None,
        timeout: float,
    ) -> Urllib3Response:
        """Send one request via the urllib3 pool manager and wrap the
        result. Query params and the body are built manually, since
        urllib3's `body=` is sent verbatim with no params/json/data
        auto-encoding."""
        full_url = url
        if query_params:
            full_url = f"{url}?{urllib.parse.urlencode(query_params, doseq=True)}"

        request_body: bytes | None = None
        if body_mode == "json" and json_body_str is not None:
            request_body = json_body_str.encode("utf-8")
        elif body_mode == "form":
            request_body = urllib.parse.urlencode(form_fields or {}).encode("utf-8")

        raw = self.session.request(
            method,
            full_url,
            body=request_body,
            headers=headers,
            timeout=timeout,
            redirect=True,
            preload_content=True,
        )
        return Urllib3Response(raw)

    def _generate_request_id(self) -> str:
        """Generate unique request ID."""
        return str(uuid.uuid4())

    def _sanitize_url_for_logging(self, url: str) -> str:
        """Remove sensitive data from URL for logging."""
        sensitive_params = ["token", "password", "secret", "key", "sid", "auth"]
        for param in sensitive_params:
            url = re.sub(rf"({param})=[^&]*", r"\1=***", url, flags=re.IGNORECASE)
        return url

    def _parse_response_body(self, response: Urllib3Response) -> Any:
        """Parse a response body as JSON, falling back to raw text."""
        try:
            return response.json()
        except Exception:
            return response.text

    def _response_body_for_logging(self, response: Urllib3Response) -> Any:
        """Size-capped representation of a response body, safe to write to
        the log file. Sensitive fields are censored downstream by the shared
        structlog processor (`censor_sensitive_data`)."""
        if len(response.content) > MAX_LOGGED_BODY_BYTES:
            return {
                "truncated": True,
                "size_bytes": len(response.content),
                "preview": response.text[:TRUNCATED_BODY_PREVIEW_CHARS],
            }
        return self._parse_response_body(response)

    def request(
        self,
        method: str,
        url: str,
        query_params: dict | None = None,
        headers: dict | None = None,
        body: Any | None = None,
        timeout: int | None = None,
    ):
        """
        Make an HTTP request with optional retry, rate limiting, and tracing.

        Parameters
        ----------
        method : str
            HTTP method (GET, POST, etc.)
        url : str
            Request URL
        query_params : dict, optional
            Query parameters
        headers : dict, optional
            Request headers
        body : any, optional
            Request body
        timeout : int, optional
            Request timeout in seconds

        Returns
        -------
        Urllib3Response
            Response object

        Raises
        ------
        ApiException
            On API errors
        """
        method = method.upper()

        if method not in {
            "GET",
            "HEAD",
            "DELETE",
            "POST",
            "PUT",
            "PATCH",
            "OPTIONS",
        }:
            raise ValueError(f"Unsupported HTTP method: {method}")

        # Apply rate limiting if enabled
        if _ENHANCED_FEATURES and self.rate_limiter:
            try:
                self.rate_limiter.acquire(timeout=30.0)
            except TimeoutError as e:
                if hasattr(self, "_sanitize_url_for_logging"):
                    logger.error("rate_limit_timeout", url=self._sanitize_url_for_logging(url))
                raise ApiException(
                    status=429,
                    reason="Rate limit exceeded",
                ) from e

        # Generate request ID for tracing (if enhanced features available)
        request_id = None
        if _ENHANCED_FEATURES:
            request_id = self._generate_request_id()
            correlation_id_context.set(request_id)

        # Drop headers with None values -- urllib3 expects header values to
        # be strings, so filter out unset ones rather than sending None.
        headers = {k: v for k, v in (headers or {}).items() if v is not None}
        if "Content-Type" not in headers:
            headers["Content-Type"] = "application/json"

        # SDK developers only: in the internal UAT environment, attach an
        # optional X-Forwarded-For header (from NEO_UAT_X_FORWARDED_FOR).
        # Never applied in production.
        host = str(getattr(self.configuration, "host", "") or "").lower().strip()
        xff = getattr(self.configuration, "uat_x_forwarded_for", None)
        if host == "uat" and xff and "X-Forwarded-For" not in headers:
            headers["X-Forwarded-For"] = xff

        # Add tracing headers if enhanced features available
        if _ENHANCED_FEATURES and request_id:
            headers["X-Request-ID"] = request_id
            if hasattr(self.configuration, "consumer_key") and self.configuration.consumer_key:
                headers["X-Client-ID"] = self.configuration.consumer_key[:8] + "***"

        try:
            content_type = headers.get("Content-Type", "")

            body_mode: str | None = None
            json_body_str: str | None = None
            form_fields: dict | None = None

            if method in {"POST", "PUT", "PATCH", "DELETE"}:
                if re.search("json", content_type, re.IGNORECASE):
                    body_mode = "json"
                    if body is not None:
                        json_body_str = json.dumps(body)

                elif re.search(
                    "x-www-form-urlencoded",
                    content_type,
                    re.IGNORECASE,
                ):
                    # Form-encoded body under the jData key (Kotak convention).
                    body_mode = "form"
                    form_fields = {"jData": json.dumps(body)} if body is not None else {}

                else:
                    raise ApiException(
                        status=0,
                        reason="Invalid Content-Type in header parameters",
                    )

            response = self._send_request(
                method,
                url,
                headers,
                query_params,
                body_mode,
                json_body_str,
                form_fields,
                timeout or self._timeout,
            )

            # One log line per request, written once the outcome is known --
            # carries the request context (method/url/body) that used to be
            # logged separately as "api_request_start", so the request and
            # its result are never split across two writes. Error responses
            # (status >= 400) are always logged (for monitoring), independent
            # of raise_on_error, which only controls whether they also raise.
            if _ENHANCED_FEATURES and request_id:
                is_error = response.status_code >= 400
                (logger.error if is_error else logger.info)(
                    "api_error_response" if is_error else "api_request_success",
                    request_id=request_id,
                    method=method,
                    url=self._sanitize_url_for_logging(url),
                    query_params=query_params,
                    body=body,
                    status_code=response.status_code,
                    reason=response.reason_phrase if is_error else None,
                    response_body=self._response_body_for_logging(response),
                    hint=session_expired_hint(response) if is_error else None,
                )

            if response.status_code >= 400 and _ENHANCED_FEATURES and self.raise_on_error:
                raise ApiException(
                    status=response.status_code,
                    reason=response.reason_phrase,
                    body=self._parse_response_body(response),
                )

            return response

        # Connection-error branch is checked before the timeout branch
        # below: urllib3.exceptions.NewConnectionError (and
        # NameResolutionError, which subclasses it) is itself a subclass
        # of urllib3.exceptions.TimeoutError, so it must be caught here
        # first or the timeout branch would swallow it with a misleading
        # "timeout" message.
        except urllib3.exceptions.NewConnectionError as exc:
            if _ENHANCED_FEATURES and request_id:
                logger.error(
                    "api_request_connection_error",
                    request_id=request_id,
                    method=method,
                    url=self._sanitize_url_for_logging(url),
                    query_params=query_params,
                    body=body,
                )
            raise ApiException(
                status=0,
                reason="Unable to connect to server",
            ) from exc

        except urllib3.exceptions.TimeoutError as exc:
            if _ENHANCED_FEATURES and request_id:
                logger.error(
                    "api_request_timeout",
                    request_id=request_id,
                    method=method,
                    url=self._sanitize_url_for_logging(url),
                    query_params=query_params,
                    body=body,
                    timeout=timeout or self._timeout,
                )
            raise ApiException(
                status=0,
                reason=f"Request timeout after {timeout or self._timeout} seconds",
            ) from exc

        except urllib3.exceptions.HTTPError as exc:
            if _ENHANCED_FEATURES and request_id:
                logger.error(
                    "api_request_failed",
                    request_id=request_id,
                    method=method,
                    url=self._sanitize_url_for_logging(url),
                    query_params=query_params,
                    body=body,
                    error=str(exc),
                    exc_info=True,
                )
            raise ApiException(
                status=0,
                reason=str(exc),
            ) from exc

    def get_rate_limit_status(self) -> dict | None:
        """
        Get current rate limit status.

        Returns
        -------
        dict or None
            Dictionary with rate limit status or None if rate limiting disabled
        """
        if _ENHANCED_FEATURES and self.rate_limiter:
            return self.rate_limiter.get_status()
        return None

    def close(self) -> None:
        """Close underlying HTTP session and release resources."""
        if self.session:
            # Best-effort close log; it must never mask the clear() below.
            try:
                if _ENHANCED_FEATURES:
                    logger.debug("rest_client_closing")
            except Exception:  # nosec B110
                pass
            # urllib3.PoolManager has no close() -- clear() is its
            # equivalent, releasing pooled connections.
            self.session.clear()

    def __enter__(self):
        """Context manager entry."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit - close session."""
        self.close()

    def __del__(self):
        """Cleanup on garbage collection."""
        with contextlib.suppress(BaseException):
            self.close()
