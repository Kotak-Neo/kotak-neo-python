import os
import sys
import types

# Must run before the first `neo_api_client` import below: neo_api_client.logger
# reads NEO_LOG_FILE_ENABLED at import time to decide whether to create a
# rotating log file. Default it off for the test session so `pytest` doesn't
# write logs/neo_api_client.log into the repo; setdefault() still lets a
# developer override it explicitly to exercise the real file-logging path.
os.environ.setdefault("NEO_LOG_FILE_ENABLED", "false")

import pytest
import structlog

from neo_api_client.api_client import ApiClient
from neo_api_client.utils.neo_utility import NeoUtility
from tests._httpmock import Mocker


@pytest.fixture(autouse=True)
def _clear_structlog_contextvars():
    """RESTClientObject binds an "environment" contextvar (via
    set_environment()) as a side effect of construction, so it sticks around
    for the rest of the log context -- correct for real usage, but without
    this it'd leak from one test's client (e.g. host="prod") into unrelated
    tests running later in the same pytest process."""
    structlog.contextvars.clear_contextvars()
    yield
    structlog.contextvars.clear_contextvars()


# The SDK transport is urllib3, not plain `requests`, so the real
# `requests_mock` package no longer intercepts anything. Register a
# stand-in -- backed by a bespoke urllib3 patch (see tests/_httpmock.py)
# -- under the same import name so `import requests_mock;
# requests_mock.Mocker()` keeps working.
if "requests_mock" not in sys.modules:
    _rm = types.ModuleType("requests_mock")
    _rm.Mocker = Mocker
    sys.modules["requests_mock"] = _rm


@pytest.fixture
def requests_mock():
    """Replacement for the pytest ``requests_mock`` fixture, backed by the
    urllib3 patch in tests/_httpmock.py."""
    mock = Mocker()
    mock.start()
    try:
        yield mock
    finally:
        mock.stop()


@pytest.fixture(autouse=True)
def _isolate_scrip_cache(tmp_path, monkeypatch):
    """Give every test its own scrip-master CSV cache directory.

    Without this, tests that mock different CSV content for the same
    exchange_segment (e.g. "nse_cm") would leak cached files into each other
    via the real on-disk cache used by search_scrip().
    """
    monkeypatch.setenv("NEO_SCRIP_CACHE_DIR", str(tmp_path / "scrip_cache"))


@pytest.fixture(autouse=True)
def _isolate_holdings_cache(tmp_path, monkeypatch):
    """Give every test its own on-disk holdings() cache directory, for the
    same reason as _isolate_scrip_cache above -- without this, tests would
    read/write the real ~/.kotak_neo/holdings_cache used by positions()."""
    monkeypatch.setenv("NEO_HOLDINGS_CACHE_DIR", str(tmp_path / "holdings_cache"))


@pytest.fixture
def api_client():
    utility = NeoUtility(
        host="prod",
        consumer_key="test_key",
    )

    utility.base_url = "https://test-api.kotak.com"
    utility.bearer_token = "dummy_token"
    utility.edit_token = "edit_token"
    utility.edit_sid = "edit_sid"
    utility.edit_rid = "edit_rid"

    return ApiClient(utility)
