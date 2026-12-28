"""Per-attempt request events, session counters and the request budget.

One `State` is shared by everything that sends through one session: a
reader, the writer composed over it, and both halves of `open_session()`.
It holds the session's pacing clock, its closed flag, its counters, the
optional observer and the optional budget. Nothing here sees a URL beyond
the path shape, an ID, a body, a header or a token.
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING

import httpx

from notion_core._errors import Kind, ReadError

if TYPE_CHECKING:
    from notion_core.pacing import SharedPacer


@dataclass(frozen=True)
class RequestEvent:
    """One attempt, reported after it ended.

    An attempt is one call into the SDK, which sends one HTTP request unless
    it fails before building it.

    - `endpoint`: the endpoint family, such as `pages.retrieve`; `other` for
      a path this package does not name.
    - `method`: the HTTP method, or an empty string if no request was built.
    - `status`: the HTTP status, or None when no answer arrived.
    - `duration_seconds`: monotonic time the attempt took.
    - `attempt`: 1 for the first attempt of a request, 2 for its first retry.
    - `rate_limited`: whether the attempt was classified as rate limited.
    - `retry_after`: seconds the answer asked to wait, or None.
    """

    endpoint: str
    method: str
    status: int | None
    duration_seconds: float
    attempt: int
    rate_limited: bool
    retry_after: float | None


def _no_failures() -> Mapping[Kind, int]:
    return MappingProxyType({})


@dataclass(frozen=True)
class RequestCounters:
    """A snapshot of one session's counters. Later requests do not change it.

    It belongs to one process and cannot be pickled; send its fields instead.

    - `attempts`: attempts made (SDK calls), retries included.
    - `succeeded`: attempts Notion answered successfully. The answer may
      still fail the package's checks afterwards.
    - `failed`: failed attempts by `ReadError` kind.
    - `rate_limited`: attempts classified as rate limited.
    - `refused`: requests or retries not sent because of the budget, shared
      pacing, or a request made from inside the observer.
    - `waited_seconds`: time slept for pacing, shared pacing and retries,
      and time shared pacing waited for its locks.
    - `observer_errors`: exceptions raised by the observer and dropped.
    """

    attempts: int = 0
    succeeded: int = 0
    failed: Mapping[Kind, int] = field(default_factory=_no_failures)
    rate_limited: int = 0
    refused: int = 0
    waited_seconds: float = 0.0
    observer_errors: int = 0


Observer = Callable[[RequestEvent], None]
# The public name for the `on_request` callback type.
RequestObserver = Observer

# (method, path segments after /v1/, family). "*" stands for one ID segment.
_ROUTES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("GET", ("databases", "*"), "databases.retrieve"),
    ("POST", ("databases",), "databases.create"),
    ("GET", ("data_sources", "*"), "data_sources.retrieve"),
    ("PATCH", ("data_sources", "*"), "data_sources.update"),
    ("POST", ("data_sources", "*", "query"), "data_sources.query"),
    ("GET", ("data_sources", "*", "templates"), "data_sources.list_templates"),
    ("GET", ("views",), "views.list"),
    ("POST", ("views",), "views.create"),
    ("GET", ("views", "*"), "views.retrieve"),
    ("PATCH", ("views", "*"), "views.update"),
    ("GET", ("pages", "*"), "pages.retrieve"),
    ("PATCH", ("pages", "*"), "pages.update"),
    ("POST", ("pages",), "pages.create"),
    ("GET", ("pages", "*", "properties", "*"), "pages.properties.retrieve"),
    ("GET", ("blocks", "*"), "blocks.retrieve"),
    ("PATCH", ("blocks", "*"), "blocks.update"),
    ("GET", ("blocks", "*", "children"), "blocks.children.list"),
    ("PATCH", ("blocks", "*", "children"), "blocks.children.append"),
    ("POST", ("file_uploads",), "file_uploads.create"),
    ("GET", ("file_uploads", "*"), "file_uploads.retrieve"),
    ("POST", ("file_uploads", "*", "send"), "file_uploads.send"),
    ("POST", ("file_uploads", "*", "complete"), "file_uploads.complete"),
)

_METHOD = re.compile(r"[A-Z]{1,10}")


def endpoint(method: str, path: str) -> str:
    """The endpoint family of a request; `other` if it is not one listed."""
    if not path.startswith("/v1/"):
        return "other"
    segments = tuple(path[len("/v1/") :].split("/"))
    for route_method, pattern, family in _ROUTES:
        if route_method == method and len(pattern) == len(segments):
            if all(p in ("*", s) for p, s in zip(pattern, segments, strict=True)):
                return family
    return "other"


class State:
    """Mutable state shared by every sender of one session."""

    def __init__(
        self,
        observer: Observer | None,
        budget: int | None,
        pacer: "SharedPacer | None",
    ) -> None:
        self.observer = observer
        self.budget = budget
        self.pacer = pacer
        self.closed = False
        self.last_request: float | None = None
        self.attempts = 0
        self.succeeded = 0
        self.failed: dict[Kind, int] = {}
        self.rate_limited = 0
        self.refused = 0
        self.waited = 0.0
        self.observer_errors = 0
        self._observing = False
        self._seen: tuple[str, str] | None = None
        self._status: int | None = None

    def counters(self) -> RequestCounters:
        return RequestCounters(
            attempts=self.attempts,
            succeeded=self.succeeded,
            failed=MappingProxyType(dict(self.failed)),
            rate_limited=self.rate_limited,
            refused=self.refused,
            waited_seconds=self.waited,
            observer_errors=self.observer_errors,
        )

    def install(self, http: httpx.Client) -> None:
        """Watch method, path and status, only when someone observes them."""
        if self.observer is not None:
            http.event_hooks["request"].append(self._on_request)
            http.event_hooks["response"].append(self._on_response)

    def _on_request(self, request: httpx.Request) -> None:
        self._seen = (request.method, request.url.path)

    def _on_response(self, response: httpx.Response) -> None:
        self._status = response.status_code

    def has_budget(self) -> bool:
        return self.budget is None or self.attempts < self.budget

    def refusal(self) -> ReadError | None:
        """Why the next attempt may not be sent, or None if it may."""
        if self._observing:
            message = "A request observer must not send requests."
        elif not self.has_budget():
            message = "The request budget of this session is used up."
        else:
            return None
        self.refused += 1
        return ReadError("fatal", message)

    def started(self) -> None:
        self.attempts += 1
        self._seen = None
        self._status = None

    def ended(
        self,
        attempt: int,
        duration: float,
        error: ReadError | None,
        *,
        limited: bool,
    ) -> None:
        """Count one finished attempt and report it to the observer."""
        if error is None:
            self.succeeded += 1
            status = self._status
        else:
            self.failed[error.kind] = self.failed.get(error.kind, 0) + 1
            status = error.status if error.status is not None else self._status
        if limited:
            self.rate_limited += 1
        if self.observer is None:
            return
        method, path = self._seen or ("", "")
        event = RequestEvent(
            endpoint=endpoint(method, path),
            method=method if _METHOD.fullmatch(method) else "",
            status=status,
            duration_seconds=max(0.0, duration),
            attempt=attempt,
            rate_limited=limited,
            retry_after=None if error is None else error.retry_after,
        )
        self._observing = True
        try:
            self.observer(event)
        except Exception:
            # The observer's failure is the caller's, not the request's: it
            # never replaces the outcome, and nothing of it is kept.
            self.observer_errors += 1
        finally:
            self._observing = False


def is_limited(error: ReadError | None, result: object) -> bool:
    """Whether an attempt counts as rate limited, as writes classify it."""
    if error is None:
        return isinstance(result, dict) and result.get("code") == "rate_limited"
    if error.kind == "blocked":
        return False
    return error.kind == "limited" or error.code == "rate_limited"
