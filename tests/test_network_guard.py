"""The test suite cannot reach the network, independently of the SDK."""

import socket

import httpx
import pytest

from tests import _network


def test_a_real_httpx_request_is_refused(network_guard: list[str]) -> None:
    # A plain httpx client with its real transport, as a misconfigured
    # reader would have. Loopback, a closed port and no proxy from the
    # environment: if the guard ever stopped working, this still sends
    # nothing off the machine.
    with (
        httpx.Client(trust_env=False) as client,
        pytest.raises(httpx.ConnectError),
    ):
        client.get("http://127.0.0.1:9/")
    assert network_guard == ["create_connection"]
    network_guard.clear()


def test_dns_lookups_are_refused(network_guard: list[str]) -> None:
    with pytest.raises(OSError, match="blocked"):
        socket.getaddrinfo("localhost", 443)
    assert network_guard == ["getaddrinfo"]
    network_guard.clear()


def test_raw_socket_connections_are_refused(network_guard: list[str]) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        with pytest.raises(OSError, match="blocked"):
            sock.connect(("127.0.0.1", 9))
        with pytest.raises(OSError, match="blocked"):
            sock.connect_ex(("127.0.0.1", 9))
    assert network_guard == ["socket.connect", "socket.connect_ex"]
    network_guard.clear()


def test_the_process_wide_guard_was_installed_before_notion_core() -> None:
    # The tests package installs it on import, before any conftest or test
    # module imports notion_core, so imports and collection are covered too.
    assert _network.imported_before_guard is False
    assert _network.attempts == []


def test_the_process_wide_guard_refuses_and_records() -> None:
    # The functions it installed, called directly rather than through the
    # per-test guard that covers them during a test.
    record: list[str] = []
    blocked = _network.refusal("create_connection", record)
    with pytest.raises(_network.NetworkBlockedError, match="blocked"):
        blocked(("127.0.0.1", 9))
    assert record == ["create_connection"]
    names = [name for _, _, name in _network.TARGETS]
    assert names == [
        "socket.connect",
        "socket.connect_ex",
        "create_connection",
        "getaddrinfo",
    ]
