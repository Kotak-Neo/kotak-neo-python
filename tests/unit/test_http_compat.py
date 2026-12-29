"""Unit tests for the Urllib3Response httpx.Response-compatible shim."""

import urllib3

from neo_api_client.http_compat import Urllib3Response


def _response(status=200, headers=None, body=b"", reason=None):
    return Urllib3Response(
        urllib3.HTTPResponse(
            body=body,
            status=status,
            headers=headers or {},
            reason=reason,
            preload_content=True,
        )
    )


def test_status_code():
    assert _response(status=404).status_code == 404


def test_headers_is_case_insensitive():
    response = _response(headers={"Content-Type": "application/json"})
    assert response.headers.get("content-type") == "application/json"


def test_content_normalizes_none_body_to_empty_bytes():
    """urllib3's own .data can be None for a response built without a real
    body -- content must still return bytes, never None."""
    response = Urllib3Response(urllib3.HTTPResponse(status=204))
    assert response.content == b""


def test_content_returns_raw_bytes():
    assert _response(body=b"hello").content == b"hello"


def test_text_defaults_to_utf8_without_charset():
    response = _response(body="café".encode(), headers={"Content-Type": "text/plain"})
    assert response.text == "café"


def test_text_honors_explicit_charset():
    """A charset= in Content-Type picks the decode encoding, not the
    utf-8 default."""
    response = _response(
        body="café".encode("iso-8859-1"),
        headers={"Content-Type": "text/plain; charset=iso-8859-1"},
    )
    assert response.text == "café"


def test_text_charset_with_trailing_params():
    """charset= followed by further ';'-separated params still parses
    just the charset value."""
    response = _response(
        body=b"hi",
        headers={"Content-Type": "text/plain; charset=ascii; boundary=x"},
    )
    assert response.text == "hi"


def test_reason_phrase():
    assert _response(status=404, reason="Not Found").reason_phrase == "Not Found"


def test_reason_phrase_defaults_to_empty_string():
    response = Urllib3Response(urllib3.HTTPResponse(status=200, reason=None))
    assert response.reason_phrase == ""


def test_is_informational():
    assert _response(status=100).is_informational is True
    assert _response(status=200).is_informational is False


def test_is_success():
    assert _response(status=200).is_success is True
    assert _response(status=404).is_success is False


def test_is_redirect():
    assert _response(status=301).is_redirect is True
    assert _response(status=200).is_redirect is False


def test_is_client_error():
    assert _response(status=404).is_client_error is True
    assert _response(status=500).is_client_error is False


def test_is_server_error():
    assert _response(status=500).is_server_error is True
    assert _response(status=404).is_server_error is False


def test_is_error_true_for_client_and_server_errors():
    assert _response(status=404).is_error is True
    assert _response(status=500).is_error is True


def test_is_error_false_for_success():
    assert _response(status=200).is_error is False


def test_json():
    response = _response(body=b'{"a": 1}')
    assert response.json() == {"a": 1}
