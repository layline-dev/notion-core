"""The test suite cannot reach the network, independently of the SDK."""

import socket
from collections.abc import Callable

import httpx
import pytest


def test_a_real_httpx_client_cannot_connect(no_network: list[str]) -> None:
    # A plain httpx client with its real transport, as a misconfigured
    # reader would have. Loopback, a closed port and no proxy from the
    # environment: if the guard ever stopped working, this still sends
    # nothing off the machine, but the attempt would not be recorded.
    with (
        httpx.Client(trust_env=False) as client,
        pytest.raises(httpx.ConnectError),
    ):
        client.get("http://127.0.0.1:9/")
    assert no_network == ["create_connection"]
    no_network.clear()


# Loopback, a closed port and a numeric address, so that without the guard
# nothing leaves the machine and no name is looked up; but the call then
# either succeeds or fails unrecorded, and the test fails.
ADDRESS = ("127.0.0.1", 9)


def _connect() -> object:
    with socket.socket() as sock:
        return sock.connect(ADDRESS)


def _connect_ex() -> object:
    with socket.socket() as sock:
        return sock.connect_ex(ADDRESS)


ENTRY_POINTS: dict[str, Callable[[], object]] = {
    "connect": _connect,
    "connect_ex": _connect_ex,
    "getaddrinfo": lambda: socket.getaddrinfo(*ADDRESS),
    "create_connection": lambda: socket.create_connection(ADDRESS, timeout=1),
}


@pytest.mark.parametrize("name", ENTRY_POINTS)
def test_each_socket_entry_point_is_refused_and_recorded(
    no_network: list[str], name: str
) -> None:
    with pytest.raises(OSError, match="blocked in tests"):
        ENTRY_POINTS[name]()
    assert no_network == [name]
    no_network.clear()
