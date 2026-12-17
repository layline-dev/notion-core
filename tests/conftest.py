"""Shared fixtures, and the guard that keeps the suite off the network.

The guard replaces the socket functions every Python HTTP stack goes
through, so it does not rely on the SDK or httpx being configured
correctly. It goes in when pytest loads this file, before httpx and
notion_core are imported below, and comes out when the session ends, or at
once if those imports fail. It is a safety net for this suite, not a
sandbox against native code.
"""

import socket
from collections.abc import Callable, Iterator
from typing import Any

import pytest  # Already loaded: pytest is what is loading this file.

# Refused connection attempts. The code under test turns connection errors
# into ReadErrors that a test could mistake for the expected outcome, so any
# attempt also fails the test that made it.
attempts: list[str] = []

_TARGETS: list[tuple[Any, str]] = [
    (socket.socket, "connect"),
    (socket.socket, "connect_ex"),
    (socket, "create_connection"),
    (socket, "getaddrinfo"),
]
_ORIGINALS = [(owner, name, getattr(owner, name)) for owner, name in _TARGETS]


def _refusal(name: str) -> Callable[..., Any]:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        attempts.append(name)
        raise OSError(f"{name} is blocked in tests")

    return refuse


def _restore() -> None:
    for owner, name, original in _ORIGINALS:
        setattr(owner, name, original)


for _owner, _name in _TARGETS:
    setattr(_owner, _name, _refusal(_name))

try:
    import httpx

    from notion_core import Reader, _reader, open_reader
    from tests.fake_notion import TOKEN, FakeClock, FakeNotion
except BaseException:
    # pytest never registers the hooks of a conftest that failed to load,
    # so pytest_sessionfinish would not run: leave the interpreter as found.
    _restore()
    raise


def pytest_sessionfinish() -> None:
    _restore()


@pytest.fixture(autouse=True)
def no_network() -> Iterator[list[str]]:
    """Fail any test that tried to connect, or during whose run one was tried."""
    yield attempts
    if attempts:
        found = list(attempts)
        attempts.clear()
        pytest.fail(f"Network access attempted: {found}")


@pytest.fixture
def notion() -> Iterator[FakeNotion]:
    fake = FakeNotion()
    yield fake
    assert not fake.unexpected, f"Unexpected requests: {fake.unexpected}"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


MakeReader = Callable[..., Reader]


@pytest.fixture
def make_reader(
    notion: FakeNotion, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> Iterator[MakeReader]:
    """Open readers through `open_reader`, wired to the fake Notion and clock.

    Keyword arguments are those of `open_reader`; the token defaults to the
    made-up test token. Every reader opened here is closed at teardown.
    """
    runtime = clock.runtime(httpx.MockTransport(notion.handler))
    monkeypatch.setattr(_reader, "_runtime", lambda: runtime)
    readers: list[Reader] = []

    def make(**options: Any) -> Reader:
        options.setdefault("token", TOKEN)
        reader = open_reader(**options)
        readers.append(reader)
        return reader

    yield make
    for reader in readers:
        reader.close()
