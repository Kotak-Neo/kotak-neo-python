import urllib3

from neo_api_client import rest
from neo_api_client.utils.neo_utility import NeoUtility


class ApiClient:
    """
    :param configuration: .Configuration object for this client
    :param header_name: a header to pass when making calls to the API.
    param header_value: a header value to pass when making calls to
        the API.
    :param pool_manager: custom urllib3.PoolManager for the underlying REST
        client (e.g. corporate proxy, mTLS, custom pooling, instrumentation).
    :param max_connections: max connections per host pool for the
        underlying REST client. Ignored if `pool_manager` is given.
        Default: 20 when not given.
    :param max_keepalive_connections: max number of distinct per-host
        connection pools kept around. Ignored if `pool_manager` is given.
        Default: 10 when not given.
    :param timeout: default request timeout in seconds for the underlying
        REST client. Default: 30 seconds when not given.
    """

    def __init__(
        self,
        configuration: NeoUtility,
        header_name: str | None = None,
        header_value: str | None = None,
        pool_manager: urllib3.PoolManager | None = None,
        max_connections: int | None = None,
        max_keepalive_connections: int | None = None,
        timeout: float | None = None,
    ):
        self.configuration = configuration
        self.rest_client = rest.RESTClientObject(
            configuration,
            pool_manager=pool_manager,
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
            timeout=timeout,
        )
        self.default_headers = {}
        if header_name is not None:
            self.default_headers[header_name] = header_value
        self.user_agent = "NeoTradeApi-python/1.0.0/python"

    @property
    def user_agent(self):
        """User agent for this API client"""
        return self.default_headers["User-Agent"]

    @user_agent.setter
    def user_agent(self, value):
        self.default_headers["User-Agent"] = value

    def set_default_header(self, header_name, header_value):
        self.default_headers[header_name] = header_value
