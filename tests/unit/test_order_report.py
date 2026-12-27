from neo_api_client.services.order_report import OrderReportAPI


def test_order_report(api_client, requests_mock):
    url = api_client.configuration.get_url_details("order_book")

    requests_mock.get(
        url,
        json={"data": []},
        status_code=200,
    )

    response = OrderReportAPI(api_client).ordered_books()

    assert response["data"] == []


def test_order_report_request_exception(api_client, monkeypatch):
    """An HTTP error in ordered_books() is caught and logged (returns None)."""
    import urllib3

    import neo_api_client.services.order_report as order_report_module

    def boom(*args, **kwargs):
        raise urllib3.exceptions.HTTPError("network down")

    monkeypatch.setattr(api_client.rest_client, "request", boom)

    logged = {}
    orig_error = order_report_module.logger.error

    def capture_error(event, **kwargs):
        logged["event"] = event
        logged.update(kwargs)
        return orig_error(event, **kwargs)

    monkeypatch.setattr(order_report_module.logger, "error", capture_error)

    result = OrderReportAPI(api_client).ordered_books()

    assert result is None
    assert logged["event"] == "order_report_request_failed"
    assert "network down" in logged["error"]


def test_order_report_surfaces_rate_limit_headers(api_client, requests_mock):
    """A Retry-After/X-RateLimit-* header on the response is surfaced under
    a `rateLimit` key, matching quotes()/expiries()/etc."""
    url = api_client.configuration.get_url_details("order_book")
    requests_mock.get(
        url,
        json={"data": []},
        status_code=200,
        headers={"Retry-After": "30"},
    )

    response = OrderReportAPI(api_client).ordered_books()

    assert response["rateLimit"] == {"Retry-After": "30"}


def test_order_report_by_id_surfaces_rate_limit_headers(api_client, requests_mock):
    order_id = "250720000007242"
    url = f"{api_client.configuration.get_url_details('order_book')}/{order_id}"
    requests_mock.get(
        url,
        json={"stat": "Ok", "data": []},
        status_code=200,
        headers={"Retry-After": "30"},
    )

    response = OrderReportAPI(api_client).ordered_book_by_id(order_id=order_id)

    assert response["rateLimit"] == {"Retry-After": "30"}


def test_order_report_surfaces_session_expired_hint_on_401(api_client, requests_mock):
    """A 401 gets a clear, actionable hint under `sessionExpired`, so callers
    don't mistake it for a generic failure and keep retrying with the same
    stale session (see CHANGELOG)."""
    url = api_client.configuration.get_url_details("order_book")
    requests_mock.get(url, json={"stat": "Not_Ok"}, status_code=401)

    response = OrderReportAPI(api_client).ordered_books()

    assert "sessionExpired" in response
    assert "totp_login()" in response["sessionExpired"]


def test_order_report_by_id_surfaces_session_expired_hint_on_401(api_client, requests_mock):
    order_id = "250720000007242"
    url = f"{api_client.configuration.get_url_details('order_book')}/{order_id}"
    requests_mock.get(url, json={"stat": "Not_Ok"}, status_code=401)

    response = OrderReportAPI(api_client).ordered_book_by_id(order_id=order_id)

    assert "sessionExpired" in response
    assert "totp_login()" in response["sessionExpired"]


def test_order_report_does_not_send_neo_fin_key(api_client, requests_mock):
    url = api_client.configuration.get_url_details("order_book")
    requests_mock.get(url, json={"data": []}, status_code=200)

    OrderReportAPI(api_client).ordered_books()

    assert "neo-fin-key" not in requests_mock.last_request.headers


def test_order_report_by_id(api_client, requests_mock):
    order_id = "250720000007242"
    url = f"{api_client.configuration.get_url_details('order_book')}/{order_id}"

    requests_mock.get(
        url,
        json={"stat": "Ok", "stCode": 200, "data": [{"nOrdNo": order_id, "ordSt": "rejected"}]},
        status_code=200,
    )

    response = OrderReportAPI(api_client).ordered_book_by_id(order_id=order_id)

    assert response["data"][0]["nOrdNo"] == order_id
    assert requests_mock.last_request.url.endswith(f"/orders/{order_id}")
    assert "neo-fin-key" not in requests_mock.last_request.headers


def test_order_report_by_id_request_exception(api_client, monkeypatch):
    """An HTTP error in the by-id path is caught and logged (returns None)."""
    import urllib3

    import neo_api_client.services.order_report as order_report_module

    def boom(*args, **kwargs):
        raise urllib3.exceptions.HTTPError("network down")

    monkeypatch.setattr(api_client.rest_client, "request", boom)

    logged = {}
    orig_error = order_report_module.logger.error

    def capture_error(event, **kwargs):
        logged["event"] = event
        logged.update(kwargs)
        return orig_error(event, **kwargs)

    monkeypatch.setattr(order_report_module.logger, "error", capture_error)

    result = OrderReportAPI(api_client).ordered_book_by_id(order_id="123")

    assert result is None
    assert logged["event"] == "order_report_request_failed"
    assert "network down" in logged["error"]
