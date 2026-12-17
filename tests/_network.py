"""Refuse network access for the whole test process.

`install()` runs when the `tests` package is imported, which is before any
conftest or test module imports `notion_core`. A per-test fixture in
`conftest.py` layers its own recording guard on top. The guard replaces the
socket functions every Python HTTP stack goes through; it is a safety net
for this suite, not a sandbox against native code.
"""

import socket
import sys
from collections.abc import Callable
from typing import Any


class NetworkBlockedError(OSError):
    """Raised by the network guard instead of opening a connection."""


# The socket entry points the guard replaces, and the name each is recorded as.
TARGETS: tuple[tuple[Any, str, str], ...] = (
    (socket.socket, "connect", "socket.connect"),
    (socket.socket, "connect_ex", "socket.connect_ex"),
    (socket, "create_connection", "create_connection"),
    (socket, "getaddrinfo", "getaddrinfo"),
)

# Attempts refused by the process-wide guard: during imports, collection, or
# a test whose own guard was missing.
attempts: list[str] = []

# Whether notion_core was already imported when the guard went in. None until
# install() runs.
imported_before_guard: bool | None = None


def refusal(name: str, record: list[str]) -> Callable[..., Any]:
    def blocked(*args: Any, **kwargs: Any) -> Any:
        record.append(name)
        raise NetworkBlockedError(f"{name} is blocked in tests")

    return blocked


def install() -> None:
    global imported_before_guard
    if imported_before_guard is not None:
        return
    imported_before_guard = "notion_core" in sys.modules
    for owner, attribute, name in TARGETS:
        setattr(owner, attribute, refusal(name, attempts))
