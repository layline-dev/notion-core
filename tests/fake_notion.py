"""A fake Notion API at the HTTP boundary, and a clock that never sleeps.

The fake is an `httpx.MockTransport` handler. It answers from per-endpoint
queues of canned replies and records every request it receives, so tests can
check exactly what went over the wire. A request nothing was queued for is
recorded as unexpected and fails the test (see `conftest.py`) instead of being
answered with something the code under test might accept.
"""

import json
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from notion_core._reader import _Runtime

# Made-up credentials, assembled from parts so secret scanners don't flag them.
TOKEN = "_".join(["ntn", "notioncore", "test", "only", "0123456789"])
# Text a real Notion error would carry. It must never reach a message or log.
PROVIDER_TEXT = " ".join(["provider", "says", "secret", "detail"])

DATABASE_ID = "00000000-0000-4000-8000-0000000000d1"
DATA_SOURCE_ID = "00000000-0000-4000-8000-0000000000d2"
PAGE_ID = "00000000-0000-4000-8000-0000000000a1"
BLOCK_ID = "00000000-0000-4000-8000-0000000000b1"

Reply = httpx.Response | Exception | Callable[[httpx.Request], httpx.Response]


def ok(body: Any, *, status: int = 200) -> httpx.Response:
    # Encoded here rather than with `json=`, which sends no body for None.
    return httpx.Response(
        status,
        content=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )


def error(
    status: int,
    code: str | None = None,
    *,
    headers: dict[str, str | bytes] | None = None,
    additional_data: dict[str, Any] | None = None,
) -> httpx.Response:
    """A Notion-style error answer, its message salted with the token."""
    body: dict[str, Any] = {
        "object": "error",
        "status": status,
        "message": f"{PROVIDER_TEXT} {TOKEN}",
        "request_id": "00000000-0000-4000-8000-00000000e001",
    }
    if code is not None:
        body["code"] = code
    if additional_data is not None:
        body["additional_data"] = additional_data
    # Some tests send raw bytes header values next to str ones. httpx accepts
    # the mix at runtime, but its type hints want one or the other.
    return httpx.Response(status, json=body, headers=headers)  # type: ignore[arg-type]


def page(number: int = 1) -> dict[str, Any]:
    return {"object": "page", "id": f"00000000-0000-4000-8000-{number:012d}"}


def block(number: int = 1) -> dict[str, Any]:
    return {"object": "block", "id": f"00000000-0000-4000-9000-{number:012d}"}


def listing(
    results: list[Any],
    *,
    next_cursor: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """A list envelope. `has_more` follows the cursor unless given."""
    body: dict[str, Any] = {
        "object": "list",
        "results": results,
        "has_more": next_cursor is not None,
        "next_cursor": next_cursor,
    }
    body.update(extra)
    return body


@dataclass
class FakeNotion:
    replies: dict[tuple[str, str], list[Reply]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    unexpected: list[str] = field(default_factory=list)

    def add(self, method: str, path: str, *replies: Reply) -> None:
        """Queue replies for `method` on a raw path such as `/v1/pages/ID`."""
        self.replies.setdefault((method, path), []).extend(replies)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.raw_path.split(b"?", 1)[0].decode("ascii")
        queue = self.replies.get((request.method, path))
        if not queue:
            self.unexpected.append(f"{request.method} {request.url}")
            return httpx.Response(418, json={"object": "error"})
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        return reply(request)

    def body(self, index: int) -> Any:
        return json.loads(self.requests[index].content)


@dataclass
class FakeClock:
    """Monotonic time that only moves when something sleeps."""

    now_monotonic: float = 1000.0
    wall: datetime = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    jitter: float = 0.5
    sleeps: list[float] = field(default_factory=list)
    interrupt_on_sleep: bool = False

    def sleep(self, seconds: float) -> None:
        if self.interrupt_on_sleep:
            raise KeyboardInterrupt
        # time.sleep refuses these too; a fake that accepted them would hide
        # a wait the real clock cannot perform.
        if seconds < 0:
            raise ValueError("sleep length must be non-negative")
        if not math.isfinite(seconds) or seconds > 9e9:
            raise OverflowError("timestamp out of range for platform time_t")
        self.sleeps.append(seconds)
        self.now_monotonic += seconds

    def monotonic(self) -> float:
        return self.now_monotonic

    def random(self) -> float:
        return self.jitter

    def now(self) -> datetime:
        return self.wall

    def runtime(self, transport: httpx.BaseTransport) -> _Runtime:
        return _Runtime(
            transport=transport,
            sleep=self.sleep,
            monotonic=self.monotonic,
            random=self.random,
            now=self.now,
        )
