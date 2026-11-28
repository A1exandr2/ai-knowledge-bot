import pytest

from scripts.proxy_bridge import is_allowed_source, parse_loopback_http_proxy


def test_parses_loopback_http_proxy_without_exposing_credentials():
    assert parse_loopback_http_proxy("http://127.0.0.1:10809") == ("127.0.0.1", 10809)


@pytest.mark.parametrize(
    "proxy_url",
    [
        "socks5://127.0.0.1:10809",
        "http://proxy.example:10809",
        "http://user:password@127.0.0.1:10809",
    ],
)
def test_rejects_unsupported_local_proxy_urls(proxy_url):
    with pytest.raises(ValueError):
        parse_loopback_http_proxy(proxy_url)


def test_bridge_only_accepts_connections_from_project_network():
    assert is_allowed_source("172.23.0.6", "172.23.0.0/16")
    assert not is_allowed_source("172.24.0.6", "172.23.0.0/16")
    assert not is_allowed_source("not-an-ip", "172.23.0.0/16")
