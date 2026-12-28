"""The reader: one SDK client, one httpx client, retries and pacing.

Retries belong to the reader alone. The SDK's own retries are turned off, so
one attempt here is exactly one HTTP request.
"""

import contextlib
import logging
import math
import random
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from types import TracebackType
from typing import Any, cast

import httpx
from notion_client import Client

from notion_core import (
    _checks,
    _document,
    _failures,
    _projection,
    _requests,
    _responses,
)
from notion_core._errors import ReadError
from notion_core._requests import RequestCounters, RequestObserver
from notion_core.document import Document
from notion_core.pacing import SharedPacer
from notion_core.schema import Schema

logger = logging.getLogger("notion_core")

# Every request goes here. There is deliberately no way to change it.
_ORIGIN = "https://api.notion.com"

_RETRYABLE = frozenset({"limited", "transient"})

# The longest wait between attempts, from Retry-After or backoff. A longer
# Retry-After is not waited for: the error is raised with `retry_after`.
_MAX_WAIT_SECONDS = 30.0


@dataclass(frozen=True)
class _Runtime:
    """What a reader uses from the outside world.

    Trusted test infrastructure, not an extension point: only the test suite
    and the smoke test replace it, by patching `_runtime`, to answer
    requests with a fake Notion and to run retries without sleeping.
    """

    transport: httpx.BaseTransport | None = None
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    random: Callable[[], float] = random.random
    now: Callable[[], datetime] = partial(datetime.now, UTC)


def _runtime() -> _Runtime:
    return _Runtime()


@dataclass(frozen=True)
class Settings:
    notion_version: str
    timeout_seconds: float
    max_attempts: int
    min_interval_seconds: float
    trust_env: bool

    @property
    def timeout_ms(self) -> int:
        # The SDK takes whole milliseconds; anything shorter becomes 1 ms.
        return max(1, round(self.timeout_seconds * 1000))


def backoff_cap(attempt: int) -> float:
    """The longest backoff after failed attempt `attempt`: 1, 2, 4, 8, 16, 30.

    The exponent is capped before the power is taken, so a long run of
    attempts cannot overflow a float.
    """
    return min(_MAX_WAIT_SECONDS, 2.0 ** min(attempt - 1, 5))


def _discarding_logger() -> logging.Logger:
    # The SDK logs request URLs, Notion's error messages and failed response
    # bodies, and sets the level of whatever logger it is given. It gets a
    # logger of its own, created outside the logging tree, that drops
    # every record.
    sdk_logger = logging.Logger("notion_core.sdk")
    sdk_logger.addHandler(logging.NullHandler())
    sdk_logger.propagate = False
    return sdk_logger


def _setup_failed(name: str) -> ReadError:
    return ReadError("fatal", f"Setting up the Notion client failed ({name}).")


_Batch = tuple[dict[str, Any], list[dict[str, Any]]]


class Reader:
    """A read session against the Notion API. Create one with `open_reader()`.

    Pacing and retries are shared by every call made through it. Use it as a
    context manager, or call `close()`. A reader is not safe to share between
    threads; give each thread its own.
    """

    def __init__(
        self,
        token: str,
        settings: Settings,
        runtime: _Runtime,
        state: _requests.State | None = None,
    ) -> None:
        self._token = token
        self._settings = settings
        self._runtime = runtime
        # Pacing, counters and the closed flag, shared with any writer or
        # reader built over the same connection.
        self._state = state or _requests.State(None, None, None)
        self._on_rate_limit: Callable[[], None] | None = None
        # Redirects are never followed and, unless asked, proxy and
        # certificate settings in the environment are ignored: the token goes
        # to Notion only. Failures here are translated outside the handler,
        # so the ReadError chains to nothing that could quote the settings.
        failure: str | None = None
        try:
            self._http = httpx.Client(
                base_url=f"{_ORIGIN}/v1/",
                timeout=settings.timeout_seconds,
                follow_redirects=False,
                trust_env=settings.trust_env,
                transport=runtime.transport,
            )
        except Exception as error:
            failure = type(error).__name__
        if failure is not None:
            raise _setup_failed(failure)
        # Never enter the SDK client's context (`with Client(...)`): in
        # notion-client 3.1 that swaps in a new default httpx client,
        # discarding this one with its transport and redirect setting. If
        # the SDK cannot be set up, the httpx client is closed and the
        # construction failure stays the one reported.
        try:
            self._sdk = Client(
                client=self._http,
                auth=token,
                base_url=_ORIGIN,
                notion_version=settings.notion_version,
                timeout_ms=settings.timeout_ms,
                retry=False,
                logger=_discarding_logger(),
                log_level=logging.WARNING,
            )
        except Exception as error:
            failure = type(error).__name__
        except BaseException:
            with contextlib.suppress(Exception):
                self._http.close()
            raise
        if failure is not None:
            cleanup = self._close_http()
            if cleanup is not None:
                failure = f"{failure}; closing also failed: {cleanup}"
            raise _setup_failed(failure)
        self._state.install(self._http)

    @property
    def _closed(self) -> bool:
        return self._state.closed

    def _sibling(self, *, max_attempts: int) -> "Reader":
        """Another view of this session: same connection, pacing and counters."""
        view = object.__new__(Reader)
        view._token = self._token
        view._settings = replace(self._settings, max_attempts=max_attempts)
        view._runtime = self._runtime
        view._state = self._state
        view._on_rate_limit = None
        view._http = self._http
        view._sdk = self._sdk
        return view

    @property
    def counters(self) -> RequestCounters:
        """A snapshot of this session's request counters."""
        return self._state.counters()

    def _close_http(self) -> str | None:
        """Close the httpx client; the type of any ordinary failure, or None."""
        try:
            self._http.close()
        except Exception as error:
            return type(error).__name__
        return None

    def __repr__(self) -> str:
        return "<Reader closed>" if self._closed else "<Reader open>"

    def __enter__(self) -> "Reader":
        self._ensure_open()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if exc_type is None:
            self.close()
            return
        # A failure while closing must not replace the block's own error.
        try:
            self.close()
        except ReadError:
            logger.warning("Closing the Notion reader failed after an earlier error.")

    def close(self) -> None:
        """Close the connections. Closing again does nothing.

        If closing fails, `ReadError` with kind `fatal` is raised, naming only
        the type of each failure: the underlying exceptions can quote the
        request. The httpx client is closed even if closing the SDK failed.
        """
        if self._closed:
            return
        self._state.closed = True
        failures: list[str] = []
        try:
            try:
                self._sdk.close()
            except Exception as error:
                failures.append(type(error).__name__)
        finally:
            try:
                self._http.close()
            except Exception as error:
                failures.append(type(error).__name__)
        if failures:
            names = ", ".join(failures)
            raise ReadError("fatal", f"Closing the Notion reader failed ({names}).")

    def get_database(self, database_id: str) -> dict[str, Any]:
        """The database object, as Notion's JSON."""
        self._ensure_open()
        database_id = _checks.object_id(database_id, "database_id", self._token)
        response = self._send(partial(self._sdk.databases.retrieve, database_id))
        return _responses.single(response, "database")

    def get_data_source(self, data_source_id: str) -> dict[str, Any]:
        """The data source object, with its property schema, as Notion's JSON."""
        self._ensure_open()
        data_source_id = _checks.object_id(
            data_source_id, "data_source_id", self._token
        )
        response = self._send(partial(self._sdk.data_sources.retrieve, data_source_id))
        return _responses.single(response, "data_source")

    def get_schema(self, source_id: str) -> Schema:
        """Fetch and check a data source snapshot, without caching it."""
        source = self.get_data_source(source_id)
        try:
            schema = Schema(source)
        except (ValueError, RecursionError):
            pass
        else:
            # get_data_source already validated the exact spelling sent.
            if schema._matches(str.__str__(source_id)):
                return schema
        raise _responses.malformed("Invalid or mismatched data source schema.")

    def iter_templates(self, data_source_id: str) -> Iterator[dict[str, Any]]:
        """Yield template metadata without selecting a default."""
        self._ensure_open()
        source = _checks.object_id(data_source_id, "data_source_id", self._token)
        return self._items(
            self._inventory(
                self._sdk.data_sources.list_templates, data_source_id=source
            )
        )

    def iter_views(self, database_id: str) -> Iterator[dict[str, Any]]:
        """Yield view references without retrieving individual views."""
        self._ensure_open()
        database = _checks.object_id(database_id, "database_id", self._token)
        return self._items(self._inventory(self._sdk.views.list, database_id=database))

    def _inventory(
        self, fetch: Callable[..., object], **scope: str
    ) -> Iterator[_Batch]:
        seen: set[str] = set()
        cursor: str | None = None
        while True:
            result = self._send(partial(fetch, **scope, **_cursor(cursor)))
            batch, items, cursor = _responses.inventory(
                result, self._token, seen, **scope
            )
            yield batch, items
            if cursor is None:
                return

    def get_view(self, view_id: str) -> dict[str, Any]:
        """Retrieve a view; partial views may omit the source."""
        self._ensure_open()
        target = _checks.object_id(view_id, "view_id", self._token)
        result = self._send(partial(self._sdk.views.retrieve, target))
        return _responses.view(result, self._token, target=target)

    def get_page(
        self, page_id: str, *, filter_properties: Sequence[str] | None = None
    ) -> dict[str, Any]:
        """The raw page, optionally requiring specific property names or IDs."""
        self._ensure_open()
        page_id = _checks.object_id(page_id, "page_id", self._token)
        selected = _projection.selection(filter_properties, self._token)
        params = {} if selected is None else {"filter_properties": selected}
        response = self._send(partial(self._sdk.pages.retrieve, page_id, **params))
        item = _responses.single(response, "page")
        if selected is not None:
            _projection.page(item, selected, self._token, target=page_id)
        return item

    def get_file_upload(self, upload_id: str) -> dict[str, Any]:
        """Retrieve raw upload state, including failed and expired uploads."""
        self._ensure_open()
        target = _checks.object_id(upload_id, "upload_id", self._token)
        response = self._send(partial(self._sdk.file_uploads.retrieve, target))
        return _responses.file_upload(response, self._token, target)

    def get_block(self, block_id: str) -> dict[str, Any]:
        """Retrieve a single raw block, checking its identity and type envelope."""
        self._ensure_open()
        target = _checks.object_id(block_id, "block_id", self._token)
        response = self._send(partial(self._sdk.blocks.retrieve, target))
        return _responses.block(response, self._token, target=target)

    def get_document(
        self,
        page_id: str,
        *,
        allow_partial: bool = False,
        max_depth: int = 32,
        max_blocks: int = 5000,
        max_requests: int = 200,
    ) -> Document:
        """Read a detached page snapshot. Partial reads expose explicit gaps."""
        self._ensure_open()
        return _document.read(
            self, page_id, allow_partial, max_depth, max_blocks, max_requests
        )

    def query_pages(
        self,
        data_source_id: str,
        *,
        filter: Mapping[str, Any] | None = None,
        sorts: Sequence[Mapping[str, Any]] | None = None,
        filter_properties: Sequence[str] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield every page a data source query matches, following cursors.

        `filter`, `sorts` and optional property names or IDs in `filter_properties`
        are copied now and sent with each request. Data sources in the results are
        skipped; any other non-page result is `malformed`.
        """
        self._ensure_open()
        data_source_id = _checks.object_id(
            data_source_id, "data_source_id", self._token
        )
        options = _checks.query_body(filter, sorts)
        selected = _projection.selection(filter_properties, self._token)
        if selected is not None:
            # The SDK separates this query parameter from the JSON body.
            options["filter_properties"] = selected

        def fetch(cursor: str | None) -> object:
            return self._sdk.data_sources.query(
                data_source_id, **options, **_cursor(cursor)
            )

        # Data sources may be interleaved with pages; skip them as usual.
        batches = self._batches(fetch, "page", skip="data_source")
        if selected is not None:
            batches = _projection.checked(
                batches, selected, self._token, data_source_id
            )
        return self._items(batches)

    def iter_block_children(
        self, block_id: str, *, page_size: int = 100
    ) -> Iterator[dict[str, Any]]:
        """Yield the direct children of a block or page, following cursors.

        It does not recurse: read the children of a block whose
        `has_children` is true with another call.
        """
        self._ensure_open()
        block_id = _checks.object_id(block_id, "block_id", self._token)
        page_size = _checks.page_size(page_size)

        return self._items(self._child_batches(block_id, page_size))

    def _child_batches(self, block_id: str, page_size: int = 100) -> Iterator[_Batch]:
        def fetch(cursor: str | None) -> object:
            return self._sdk.blocks.children.list(
                block_id, page_size=page_size, **_cursor(cursor)
            )

        return self._batches(fetch, "block")

    def iter_property_items(
        self, page_id: str, property_id: str
    ) -> Iterator[dict[str, Any]]:
        """Yield the property items Notion returns for one page property.

        A page object holds at most 25 references per relation, people or
        rich-text property; this follows the cursors to read all of them. The
        list envelope around the items is not returned. A property that is
        not paginated yields its single property item. `property_id` is the
        `id` of the property exactly as Notion returns it.
        """
        self._ensure_open()
        page_id = _checks.object_id(page_id, "page_id", self._token)
        property_id = _checks.property_id(property_id, self._token)

        return self._items(self._property_batches(page_id, property_id, single=True))

    def _property_batches(
        self, page_id: str, property_id: str, *, single: bool = False
    ) -> Iterator[_Batch]:
        def fetch(cursor: str | None) -> object:
            return self._sdk.pages.properties.retrieve(
                page_id, property_id, **_cursor(cursor)
            )

        return self._batches(fetch, "property_item", single=single)

    def _ensure_open(self) -> None:
        if self._closed:
            raise ReadError("closed", "The Notion reader is closed.")

    def _items(self, batches: Iterator[_Batch]) -> Iterator[dict[str, Any]]:
        for _, items in batches:
            for item in items:
                yield item
                # A caller may have closed the reader while holding this item.
                self._ensure_open()

    def _batches(
        self,
        fetch: Callable[[str | None], object],
        item_type: str,
        *,
        skip: str | None = None,
        single: bool = False,
    ) -> Iterator[_Batch]:
        # One advance per logical request, even for an empty results array.
        seen: set[str] = set()
        cursor: str | None = None
        while True:
            response = self._send(partial(fetch, cursor))
            if cursor is None and single and _responses.is_object(response, item_type):
                _responses.check_request_status(response)
                if item_type == "property_item" and response.get("type") == "files":
                    _responses.check_terminal(response)
                yield response, [response]
                return
            items, cursor = _responses.batch(
                response, item_type, seen, self._token, skip=skip
            )
            yield cast(dict[str, Any], response), items
            if cursor is None:
                return

    def _send(self, call: Callable[[], object]) -> object:
        """Send one read, retrying what can be retried."""
        attempt = 1
        while True:
            self._ensure_open()
            self._prepare()
            outcome = self._attempt(call, attempt)
            if not isinstance(outcome, _failures.Failure):
                return outcome
            error, wait = outcome
            if error.kind not in _RETRYABLE or attempt >= self._settings.max_attempts:
                raise error
            if wait is None:
                delay = backoff_cap(attempt) * self._runtime.random()
            elif wait <= _MAX_WAIT_SECONDS:
                delay = wait
            else:
                raise error
            if not self._state.has_budget():
                # Nothing more would be sent, so nothing more is waited for.
                self._state.refused += 1
                error.add_note("Not retried: the request budget is used up.")
                raise error
            logger.info(
                "Notion read failed (%s, %s), attempt %d of %d; retry backoff %.2f s.",
                error.kind,
                f"status {error.status}" if error.status else "no status",
                attempt,
                self._settings.max_attempts,
                delay,
            )
            self._wait(delay)
            attempt += 1

    def _prepare(self) -> None:
        """Everything before an attempt: budget, session and shared pacing.

        Raises `ReadError` if the attempt may not be sent. Nothing has been
        sent then, for a read or a write.
        """
        refusal = self._state.refusal()
        if refusal is not None:
            raise refusal
        self._pace()
        pacer = self._state.pacer
        if pacer is not None:
            try:
                pacer._acquire(self._runtime.monotonic, self._wait, self._waited)
            except ReadError:
                self._state.refused += 1
                raise

    def _attempt(self, call: Callable[[], object], attempt: int = 1) -> object:
        # A failure is returned, not raised, and classified only after the
        # handler has ended. Nothing raised from here on can carry the SDK or
        # httpx error as its context: those hold Notion's message text and
        # the request. The caller raises the ReadError, also outside.
        state = self._state
        state.started()
        begun = self._observed_start()
        failed: Exception | None = None
        result: object = None
        try:
            result = call()
        except Exception as error:
            failed = error
        finally:
            ended = self._runtime.monotonic()
            state.last_request = ended
        duration = 0.0 if begun is None else ended - begun
        if failed is None:
            # Signal bulk before read or write validation can reject the receipt.
            limited = _requests.is_limited(None, result)
            if limited and self._on_rate_limit is not None:
                self._on_rate_limit()
            state.ended(attempt, duration, None, limited=limited)
            return result
        failure = self._classify(failed)
        failure = self._share_cooldown(failure)
        state.ended(
            attempt,
            duration,
            failure.error,
            limited=_requests.is_limited(failure.error, None),
        )
        return failure

    def _observed_start(self) -> float | None:
        # Read only for an observer, and never allowed to stop the request:
        # without one, the clock is consulted exactly as before.
        if self._state.observer is None:
            return None
        try:
            return self._runtime.monotonic()
        except Exception:
            return None

    def _share_cooldown(self, failure: _failures.Failure) -> _failures.Failure:
        pacer = self._state.pacer
        if pacer is None or failure.error.kind != "limited" or failure.wait is None:
            return failure
        if pacer._defer(failure.wait, self._runtime.monotonic, self._waited):
            return failure
        # The other sessions cannot see this cooldown: do not retry into it.
        failure.error.add_note("The shared cooldown could not be recorded.")
        return _failures.Failure(failure.error, math.inf)

    def _classify(self, error: Exception) -> _failures.Failure:
        # A bug or an odd answer while classifying becomes a fatal ReadError
        # naming only the type, built outside the handler.
        problem: str | None = None
        try:
            return _failures.classify(error, self._runtime.now, self._token)
        except Exception as unexpected:
            problem = type(unexpected).__name__
        message = f"Classifying a failed Notion read failed ({problem})."
        return _failures.Failure(ReadError("fatal", message), None)

    def _pace(self) -> None:
        interval = self._settings.min_interval_seconds
        last = self._state.last_request
        if interval and last is not None:
            wait = interval - (self._runtime.monotonic() - last)
            if wait > 0:
                self._wait(wait)

    def _wait(self, seconds: float) -> None:
        self._runtime.sleep(seconds)
        self._waited(seconds)

    def _waited(self, seconds: float) -> None:
        # Sleeps, and the time shared pacing waited for its state's lock.
        self._state.waited += seconds


def _cursor(cursor: str | None) -> dict[str, str]:
    return {} if cursor is None else {"start_cursor": cursor}


def open_reader(
    *,
    token: str,
    notion_version: str = "2025-09-03",
    timeout_seconds: float = 30.0,
    max_attempts: int = 1,
    min_interval_seconds: float = 0.0,
    trust_env: bool = False,
    on_request: RequestObserver | None = None,
    request_budget: int | None = None,
    shared_pacer: SharedPacer | None = None,
) -> Reader:
    """Open a read session. Use the reader as a context manager.

    Nothing is sent until a read is made. Raises `ReadError` with kind
    `invalid` if an argument is unusable; every argument is checked before
    anything is built.

    - `token`: the integration's secret. It is sent to Notion only.
    - `notion_version`: the `Notion-Version` header, a date such as
      `2025-09-03`.
    - `timeout_seconds`: a limit applied separately to connecting, sending,
      waiting for the answer and waiting for a pooled connection. Up to
      86 400; the SDK rounds it to whole milliseconds, at least 1 ms.
    - `max_attempts`: attempts per request, counting the first. Only
      `limited` and `transient` failures are tried again.
    - `min_interval_seconds`: the least time between the end of one request
      and the start of the next on this reader. Up to 86 400.
    - `trust_env`: read proxy and certificate settings from the environment,
      as httpx does.
    - `on_request`: called with one `RequestEvent` after each HTTP attempt.
      An exception it raises is dropped and counted.
    - `request_budget`: the most HTTP attempts this session may send. A read
      that would exceed it is not sent and raises `ReadError` (`fatal`).
    - `shared_pacer`: a `notion_core.pacing.SharedPacer` that paces this
      session together with sessions in other processes.
    """
    settings = Settings(
        notion_version=_checks.notion_version(notion_version),
        timeout_seconds=_checks.timeout_seconds(timeout_seconds),
        max_attempts=_checks.max_attempts(max_attempts),
        min_interval_seconds=_checks.min_interval_seconds(min_interval_seconds),
        trust_env=_checks.trust_env(trust_env),
    )
    state = coordination(on_request, request_budget, shared_pacer)
    return Reader(_checks.token(token), settings, _runtime(), state)


def coordination(
    on_request: RequestObserver | None,
    request_budget: int | None,
    shared_pacer: SharedPacer | None,
) -> _requests.State:
    """Check the request options and build the state they share."""
    # The checks hold at runtime whatever the annotations promise.
    if on_request is not None and not callable(on_request):
        raise _checks.invalid("on_request must be a callable or None.")
    if request_budget is not None and (
        isinstance(request_budget, bool)
        or not isinstance(request_budget, int)
        or request_budget < 1
    ):
        raise _checks.invalid("request_budget must be a positive integer or None.")
    if shared_pacer is not None and not isinstance(shared_pacer, SharedPacer):
        raise _checks.invalid("shared_pacer must be a SharedPacer or None.")
    return _requests.State(on_request, request_budget, shared_pacer)
