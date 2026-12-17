"""Exercise an installed copy of the package, not the source tree.

Run it from outside the repository, with the interpreter of an environment
the built wheel was installed into:

    python /path/to/scripts/smoke_test.py

A test run from the repository root can pass against the source files while
the wheel is broken or missing a module. This one fails unless the package is
imported from site-packages. It sends nothing over the network: the socket
entry points are replaced with refusals before anything else is imported.
"""

import socket
import sys
from typing import Any

attempts: list[str] = []


def refusal(name: str) -> Any:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        attempts.append(name)
        raise OSError(f"{name} is blocked in the smoke test")

    return refuse


socket.socket.connect = refusal("socket.connect")  # type: ignore[method-assign]
socket.socket.connect_ex = refusal("socket.connect_ex")  # type: ignore[method-assign]
socket.create_connection = refusal("create_connection")
socket.getaddrinfo = refusal("getaddrinfo")

assert "notion_core" not in sys.modules, "notion_core imported before the guard"

import importlib.util  # noqa: E402
from pathlib import Path  # noqa: E402

import notion_core  # noqa: E402

location = Path(notion_core.__file__).resolve()
assert "site-packages" in location.parts, f"imported from the source tree: {location}"
assert (location.parent / "py.typed").exists(), "py.typed missing from the wheel"
assert importlib.util.find_spec("django") is None, "django is installed"
assert "django" not in sys.modules

# The guard itself, so a broken guard cannot pass silently.
try:
    socket.create_connection(("127.0.0.1", 9))
except OSError:
    pass
assert attempts == ["create_connection"], attempts

print(
    f"notion-core {notion_core.__version__} OK from {location.parent}", file=sys.stderr
)
