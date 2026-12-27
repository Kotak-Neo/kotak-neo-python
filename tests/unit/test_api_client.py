import urllib3

from neo_api_client.api_client import ApiClient
from neo_api_client.utils.neo_utility import NeoUtility


def test_user_agent():
    config = NeoUtility(host="prod")

    client = ApiClient(config)

    assert client.user_agent == "NeoTradeApi-python/1.0.0/python"


def test_set_default_header():
    config = NeoUtility(host="prod")

    client = ApiClient(config)

    client.set_default_header("test", "value")

    assert client.default_headers["test"] == "value"


def test_init_with_header_name_seeds_default_headers():
    """Passing header_name/header_value populates default_headers at init."""
    config = NeoUtility(host="prod")

    client = ApiClient(config, header_name="X-Custom", header_value="hello")

    assert client.default_headers["X-Custom"] == "hello"


def test_init_with_pool_manager_reaches_underlying_session():
    """pool_manager= is threaded through to the REST client's session."""
    config = NeoUtility(host="prod")
    custom_pool_manager = urllib3.PoolManager()

    client = ApiClient(config, pool_manager=custom_pool_manager)

    assert client.rest_client.session is custom_pool_manager


def test_init_with_max_connections_reaches_underlying_session():
    """max_connections= is threaded through to the REST client's session."""
    config = NeoUtility(host="prod")

    client = ApiClient(config, max_connections=7)

    assert client.rest_client.session.connection_pool_kw["maxsize"] == 7


def test_init_with_timeout_reaches_underlying_session():
    """timeout= is threaded through to the REST client."""
    config = NeoUtility(host="prod")

    client = ApiClient(config, timeout=45)

    assert client.rest_client._timeout == 45
