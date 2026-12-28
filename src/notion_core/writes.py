"""Synchronous page writes. A write is never replayed."""

import contextlib
from collections.abc import Callable, Mapping, Sequence
from types import TracebackType
from typing import Any, Literal
from uuid import UUID

from notion_core import (
    _checks,
    _failures,
    _provisioning,
    _reader,
    _requests,
    _responses,
    _schema_updates,
    _uploads,
)
from notion_core import _write_payloads as _payloads
from notion_core._errors import Kind, ReadError
from notion_core._requests import RequestCounters
from notion_core.media import UploadReference
from notion_core.pacing import SharedPacer
from notion_core.schema import Schema as _Schema

__all__ = [
    "Session",
    "UploadStream",
    "WriteError",
    "Writer",
    "open_session",
    "open_writer",
]

# What `Writer.upload_file` reads from: any object with `read(n) -> bytes`,
# such as a file opened in binary mode.
UploadStream = _uploads.Stream

_Outcome = Literal["not_sent", "rejected", "unknown"]


class WriteError(Exception):
    """Check outcome before kind: an unknown write may have succeeded."""

    def __init__(
        self,
        kind: Kind | Literal["cleanup"],
        outcome: _Outcome,
        *,
        status: int | None = None,
        code: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(kind, outcome)
        self.kind = kind
        self.outcome = outcome
        self.status = status
        self.code = code
        self.retry_after = retry_after
        self.stage: str | None = None
        self.upload_id: str | None = None
        self.part_number: int | None = None

    def __str__(self) -> str:
        if self.kind == "cleanup":
            return "Closing the writer failed. Do not repeat prior writes."
        return f"Notion write: {self.outcome} ({self.kind})."


def _failure(error: ReadError) -> WriteError:
    # The single-attempt classifier has already dropped provider text and
    # unrecognised codes. Even a rate limit on a 5xx cannot prove rejection.
    status = error.status
    rejected = status is not None and 400 <= status < 500 and status != 408
    kind = error.kind
    if error.code == "rate_limited" and kind != "blocked":
        kind = "limited"
    failure = WriteError(
        kind,
        "rejected" if rejected else "unknown",
        status=status,
        code=error.code,
        retry_after=error.retry_after,
    )
    # Only this package's own notes, such as an unrecorded shared cooldown.
    for note in getattr(error, "__notes__", ()):
        failure.add_note(note)
    return failure


def _parent(parent: Mapping[str, str], token: str) -> dict[str, str]:
    if not isinstance(parent, Mapping):
        raise ValueError
    ((raw_key, uid),) = parent.items()
    supported = ("page_id", "data_source_id")
    key = _payloads._bounded_string(raw_key, max(map(len, supported)))
    if key not in supported:
        raise ValueError
    return {key: _checks.object_id(uid, key, token)}


def _properties(properties: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(properties, Mapping):
        raise ValueError
    snapshot: dict[str, Any] = _payloads._snapshot(properties)
    return snapshot


def _attachments(body: dict[str, Any], token: str) -> set[str]:
    """Collect reconciliation IDs from detached native blocks and files entries."""
    ids: dict[UUID, str] = {}

    def remember(data: dict[str, Any]) -> None:
        uid = _checks.object_id(data["file_upload"]["id"], "upload_id", token)
        ids.setdefault(UUID(uid), uid)

    def collect(items: list[dict[str, Any]]) -> None:
        for item in items:
            data = item[item["type"]]
            if "file_upload" in data:
                remember(data)
            if "children" in data:
                collect(data["children"])

    collect(body.get("children", []))
    for prop in body.get("properties", {}).values():
        files = prop.get("files")
        if isinstance(files, list):
            for entry in files:
                if isinstance(entry, dict) and entry.get("type") == "file_upload":
                    remember(entry)
    return set(ids.values())


def _page(
    result: object,
    target: dict[str, str] | str,
    token: str,
    *,
    terminal: bool = False,
) -> dict[str, Any]:
    page = _responses.single(result, "page")
    if terminal:
        _responses.check_terminal(page)
    returned_id = _checks.object_id(page.get("id"), "id", token)
    if isinstance(target, str):
        if UUID(returned_id) != UUID(target):
            raise ValueError
        return page
    parent = target
    if "parent" in page:
        actual = page["parent"]
        (key,) = parent
        other = "data_source_id" if key == "page_id" else "page_id"
        if (
            not isinstance(actual, dict)
            or actual.get("type", key) != key
            or other in actual
        ):
            raise ValueError
        # UUID alone accepts braces, URNs and misplaced dashes.
        returned = _checks.object_id(actual.get(key), key, token)
        if "database_id" in actual:
            _checks.object_id(actual["database_id"], "database_id", token)
        if UUID(returned) != UUID(parent[key]):
            raise ValueError
    return page


def _append_body(
    target: str, items: list[dict[str, Any]], after: str | None, version: str
) -> dict[str, Any]:
    body: dict[str, Any] = {"children": items}
    if after is not None:
        if UUID(after) == UUID(target):
            raise ValueError
        if version == "2025-09-03":
            body["after"] = after
        elif version == "2026-12-01":
            body["position"] = {"type": "after_block", "after_block": {"id": after}}
        else:
            raise ValueError
    _payloads.check_size(body)
    return body


class Writer:
    """One writer session per thread. Use open_writer() to create it."""

    def __init__(
        self,
        *,
        token: str,
        notion_version: str = "2025-09-03",
        timeout_seconds: float = 30.0,
        min_interval_seconds: float = 0.0,
        on_request: _requests.RequestObserver | None = None,
        request_budget: int | None = None,
        shared_pacer: SharedPacer | None = None,
    ) -> None:
        # Compose rather than inherit: share setup, pacing, one SDK and
        # cleanup without exposing reads or entering the read retry loop.
        try:
            self._session = _reader.open_reader(
                token=token,
                notion_version=notion_version,
                timeout_seconds=timeout_seconds,
                min_interval_seconds=min_interval_seconds,
                on_request=on_request,
                request_budget=request_budget,
                shared_pacer=shared_pacer,
            )
        except ReadError as exc:
            failure = WriteError(exc.kind, "not_sent")
        else:
            return
        raise failure

    @classmethod
    def _over(cls, session: _reader.Reader) -> "Writer":
        """A writer sending through an existing session, one attempt each."""
        writer = cls.__new__(cls)
        writer._session = session._sibling(max_attempts=1)
        return writer

    @property
    def counters(self) -> RequestCounters:
        """A snapshot of this session's request counters."""
        return self._session.counters

    def _ensure_open(self) -> None:
        if self._session._closed:
            raise WriteError("closed", "not_sent")

    def __enter__(self) -> "Writer":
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
        else:
            with contextlib.suppress(WriteError):
                self.close()

    def close(self) -> None:
        """Close once. A cleanup failure says nothing about prior writes."""
        try:
            self._session.close()
        except ReadError:
            pass
        else:
            return
        raise WriteError("cleanup", "unknown")

    def upload_file(
        self,
        stream: UploadStream,
        *,
        filename: str,
        content_type: str,
        size: int | None = None,
    ) -> UploadReference:
        """Upload from the current position without closing or attaching the stream."""
        self._ensure_open()
        transfer = _uploads.Upload(self)
        try:
            return transfer.run(stream, filename, content_type, size)
        except Exception as exc:
            if transfer.stage in ("validate", "read"):
                failure = WriteError("invalid", "not_sent")
            elif isinstance(exc, WriteError):
                failure = exc
            else:
                failure = WriteError("fatal", "unknown")
        failure.stage = transfer.stage
        failure.upload_id = transfer.uid
        failure.part_number = transfer.number
        raise failure

    def update_page_cover(
        self, page_id: str, *, cover: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Attach an uploaded cover once, without reading or changing properties."""
        self._ensure_open()
        session = self._session
        try:
            target = _checks.object_id(page_id, "page_id", session._token)
            data = _payloads.cover(cover)
            uid = _checks.object_id(
                data["file_upload"]["id"], "upload_id", session._token
            )
            _payloads.check_size({"cover": data})
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:

            def receipt(result: object) -> dict[str, Any]:
                page = _page(result, target, session._token, terminal=True)
                _responses.attachment(page.get("cover"), uid)
                return page

            return self._write(
                lambda: session._sdk.pages.update(page_id=target, cover=data),
                receipt,
                attachments={uid},
            )
        raise failure

    def create_database(
        self, *, parent_page_id: str, title: str, initial_data_source: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Create one database with its initial source; never amend a schema."""
        self._ensure_open()
        session = self._session
        try:
            target = _checks.object_id(parent_page_id, "parent_page_id", session._token)
            body = _provisioning.database(
                target, title, initial_data_source, session._token
            )
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:
            return self._write(
                lambda: session._sdk.databases.create(**body),
                lambda result: _responses.database_created(
                    result, session._token, target
                ),
            )
        raise failure

    # Set only for a bulk schema operation. A direct call retains its usual
    # error mapping and readback behavior.
    _schema_guard: Callable[[dict[str, Any] | ReadError, bool], None] | None = None

    def _schema_read(self, target: str, *, final: bool) -> _Schema:
        try:
            schema = self._session.get_schema(target)
        except ReadError as exc:
            if self._schema_guard is not None:
                self._schema_guard(exc, final)
            raise
        if self._schema_guard is not None:
            self._schema_guard(schema.raw, final)
        return schema

    def update_schema(
        self,
        data_source_id: str,
        *,
        expected: _Schema,
        additions: Mapping[str, Any],
        updates: Mapping[str, Any],
        related: _Schema | None = None,
    ) -> _Schema:
        """Check a snapshot, PATCH once, and return a verified fresh snapshot."""
        self._ensure_open()
        session = self._session
        try:
            target = _checks.object_id(data_source_id, "data_source_id", session._token)
            plan = _schema_updates.Plan(
                target, expected, additions, updates, session._token, related
            )
            plan.check(self._schema_read(target, final=False), before=True)
            if plan.related is not None:
                plan.related.check(self._schema_read(plan.related.target, final=False))
        except ReadError as exc:
            failure = WriteError(exc.kind, "not_sent")
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:

            def receipt(result: object) -> dict[str, Any]:
                raw = _responses.single(result, "data_source")
                if self._schema_guard is not None:
                    self._schema_guard(raw, False)
                confirmed = plan.check(_Schema(raw))
                primary = plan.readback(
                    confirmed, self._schema_read(target, final=True)
                )
                if plan.related is not None:
                    plan.related.check(
                        self._schema_read(plan.related.target, final=True), primary
                    )
                return primary

            return _Schema(
                self._write(
                    lambda: session._sdk.data_sources.update(
                        target, properties=plan.properties
                    ),
                    receipt,
                )
            )
        raise failure

    def create_view(
        self, *, database_id: str, data_source_id: str, raw_view: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Create a normal view, requiring a receipt scoped to both IDs."""
        self._ensure_open()
        session = self._session
        try:
            database = _checks.object_id(database_id, "database_id", session._token)
            source = _checks.object_id(data_source_id, "data_source_id", session._token)
            if UUID(database) == UUID(source):
                raise ValueError
            body = _provisioning.view(raw_view, session._token, creating=True)
            body.update(database_id=database, data_source_id=source)
            _payloads.check_size(body)
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:
            return self._write(
                lambda: session._sdk.views.create(**body),
                lambda result: _responses.view(
                    result,
                    session._token,
                    database_id=database,
                    data_source_id=source,
                    layout=body["type"],
                    writing=True,
                ),
            )
        raise failure

    def create_linked_view(
        self,
        *,
        parent_page_id: str,
        data_source_id: str,
        raw_view: Mapping[str, Any],
        after_block_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a linked database and view on a page in one POST, without reads."""
        self._ensure_open()
        session = self._session
        try:
            body, reserved = _provisioning.linked_view(
                parent_page_id, data_source_id, raw_view, after_block_id, session._token
            )
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:
            return self._write(
                lambda: session._sdk.views.create(**body),
                lambda result: _responses.view(
                    result,
                    session._token,
                    data_source_id=body["data_source_id"],
                    layout=body["type"],
                    writing=True,
                    reserved=reserved,
                ),
            )
        raise failure

    def update_view(
        self, view_id: str, *, raw_changes: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Patch explicit settings once, without retrieving or merging the view."""
        self._ensure_open()
        session = self._session
        try:
            target = _checks.object_id(view_id, "view_id", session._token)
            body = _provisioning.view(raw_changes, session._token, creating=False)
            _payloads.check_size(body)
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:
            return self._write(
                lambda: session._sdk.views.update(target, **body),
                lambda result: _responses.view(
                    result,
                    session._token,
                    target=target,
                    layout=body.get("configuration", {}).get("type"),
                    writing=True,
                ),
            )
        raise failure

    def create_page(
        self,
        *,
        parent: Mapping[str, str],
        raw_properties: Mapping[str, Any],
        children: Sequence[Mapping[str, Any]] | None = None,
        template_id: str | None = None,
    ) -> dict[str, Any]:
        """POST once with optional children or an asynchronous template."""
        session = self._session
        self._ensure_open()
        try:
            target = _parent(parent, session._token)
            body: dict[str, Any] = {
                "parent": target,
                "properties": _properties(raw_properties),
            }
            if template_id is not None:
                body["template"] = _payloads.template(
                    target, template_id, children, session._token
                )
                _provisioning.check_token(body["properties"], session._token)
            elif children is not None:
                body["children"] = _payloads.children(children)
            _payloads.check_size(body)
            attachments = _attachments(body, session._token)
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:

            def receipt(result: object) -> dict[str, Any]:
                require_parent = "children" in body or "template" in body
                check_content = require_parent or bool(attachments)
                page = _page(result, target, session._token, terminal=check_content)
                if require_parent and "parent" not in page:
                    raise ValueError
                if "template" in body:
                    ids = [
                        page["id"],
                        target["data_source_id"],
                        body["template"]["template_id"],
                    ]
                    if "database_id" in page["parent"]:
                        ids.append(page["parent"]["database_id"])
                    if len(set(map(UUID, ids))) != len(ids):
                        raise ValueError
                if check_content:
                    (key,) = target
                    allowed = {key, "type"}
                    if key == "data_source_id":
                        allowed.add("database_id")
                    if set(page.get("parent", {})) - allowed or UUID(
                        page["id"]
                    ) == UUID(target[key]):
                        raise ValueError
                return page

            return self._write(
                lambda: session._sdk.pages.create(**body),
                receipt,
                attachments=attachments,
            )
        # Raise outside handlers: exception context can contain caller data.
        raise failure

    def update_page_properties(
        self, page_id: str, *, raw_properties: Mapping[str, Any]
    ) -> dict[str, Any]:
        """PATCH only the supplied properties once and return the raw page."""
        self._ensure_open()
        try:
            target = _checks.object_id(page_id, "page_id", self._session._token)
            properties = _properties(raw_properties)
            body = {"properties": properties}
            _payloads.check_size(body)
            attachments = _attachments(body, self._session._token)
            if not properties:
                raise ValueError
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:
            session = self._session
            return self._write(
                lambda: session._sdk.pages.update(
                    page_id=target, properties=properties
                ),
                lambda result: _page(
                    result, target, session._token, terminal=bool(attachments)
                ),
                attachments=attachments,
            )
        raise failure

    def append_children(
        self,
        parent_id: str,
        *,
        children: Sequence[Mapping[str, Any]],
        after: str | None = None,
    ) -> dict[str, Any]:
        """Append one ordered batch, optionally after a sibling."""
        self._ensure_open()
        session = self._session
        try:
            target = _checks.object_id(parent_id, "parent_id", session._token)
            items = _payloads.children(children)
            if after is not None:
                after = _checks.object_id(after, "after", session._token)
            body = _append_body(target, items, after, session._settings.notion_version)
            attachments = _attachments(body, session._token)
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:
            return self._write(
                lambda: session._sdk.blocks.children.append(target, **body),
                lambda result: _responses.appended(
                    result, session._token, target, items, after
                ),
                attachments=attachments,
            )
        raise failure

    def update_block(
        self, block_id: str, *, raw_block: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Patch only the supplied content fields of one block."""
        self._ensure_open()
        session = self._session
        try:
            target = _checks.object_id(block_id, "block_id", session._token)
            body = _payloads.update(raw_block)
            (kind,) = body
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:
            return self._write(
                lambda: session._sdk.blocks.update(target, **body),
                lambda result: _responses.block(
                    result, session._token, target=target, expected=kind
                ),
            )
        raise failure

    def set_page_in_trash(self, page_id: str, *, in_trash: bool) -> dict[str, Any]:
        """Trash or restore a page, requiring confirmation of the requested state."""
        self._ensure_open()
        session = self._session
        try:
            target = _checks.object_id(page_id, "page_id", session._token)
            if type(in_trash) is not bool:
                raise ValueError
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:

            def receipt(result: object) -> dict[str, Any]:
                page = _page(result, target, session._token, terminal=True)
                if (
                    page.get("in_trash") is not in_trash
                    or page.get("archived", in_trash) is not in_trash
                ):
                    raise ValueError
                return page

            return self._write(
                lambda: session._sdk.pages.update(page_id=target, in_trash=in_trash),
                receipt,
            )
        raise failure

    def _write(
        self,
        send: Callable[[], object],
        receipt: Callable[[object], dict[str, Any]],
        *,
        before_send: Callable[[], None] | None = None,
        attachments: set[str] | None = None,
    ) -> dict[str, Any]:
        session = self._session
        outcome: _Outcome = "not_sent"
        refusal: ReadError | None = None
        try:
            try:
                session._prepare()
            except ReadError as exc:
                # Budget or shared pacing: refused before anything was sent.
                refusal = exc
            if refusal is None:
                self._ensure_open()
                if before_send is not None:
                    before_send()
                outcome = "unknown"
                result = session._attempt(send)
        except Exception:
            # A clock failure after sending cannot establish non-delivery.
            failure = WriteError("fatal", outcome)
        else:
            if refusal is not None:
                failure = WriteError(
                    refusal.kind, "not_sent", retry_after=refusal.retry_after
                )
            elif isinstance(result, _failures.Failure):
                failure = _failure(result.error)
            else:
                try:
                    return receipt(result)
                except Exception:
                    failure = WriteError("malformed", "unknown")
        if attachments:
            failure.stage = "attach"
            if len(attachments) == 1:
                (failure.upload_id,) = attachments
        raise failure


def open_writer(
    *,
    token: str,
    notion_version: str = "2025-09-03",
    timeout_seconds: float = 30.0,
    min_interval_seconds: float = 0.0,
    on_request: _requests.RequestObserver | None = None,
    request_budget: int | None = None,
    shared_pacer: SharedPacer | None = None,
) -> Writer:
    """Open a writer without making a request. No redirects, proxies or retries.

    `on_request`, `request_budget` and `shared_pacer` work as for
    `open_reader()`. A write the budget or shared pacing refuses raises
    `WriteError` with outcome `not_sent`.
    """
    return Writer(
        token=token,
        notion_version=notion_version,
        timeout_seconds=timeout_seconds,
        min_interval_seconds=min_interval_seconds,
        on_request=on_request,
        request_budget=request_budget,
        shared_pacer=shared_pacer,
    )


class Session:
    """A reader and a writer over one connection. Use `open_session()`.

    Both send through one SDK client, one pacing clock, one optional shared
    pacer, one budget and one set of counters. Closing the session, the
    reader or the writer closes all three. Use it from one thread.
    """

    def __init__(self, reader: _reader.Reader) -> None:
        self._reader = reader
        self._writer = Writer._over(reader)

    def __repr__(self) -> str:
        return "<Session closed>" if self._reader._closed else "<Session open>"

    @property
    def reader(self) -> _reader.Reader:
        """The reader. Reads retry as `max_attempts` allows."""
        return self._reader

    @property
    def writer(self) -> Writer:
        """The writer. Every write is one attempt, never retried."""
        return self._writer

    @property
    def counters(self) -> RequestCounters:
        """A snapshot of the counters both halves share."""
        return self._reader.counters

    def __enter__(self) -> "Session":
        self._reader.__enter__()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._reader.__exit__(exc_type, exc, traceback)

    def close(self) -> None:
        """Close both halves. A failure raises `ReadError` with kind `fatal`."""
        self._reader.close()


def open_session(
    *,
    token: str,
    notion_version: str = "2025-09-03",
    timeout_seconds: float = 30.0,
    max_attempts: int = 1,
    min_interval_seconds: float = 0.0,
    on_request: _requests.RequestObserver | None = None,
    request_budget: int | None = None,
    shared_pacer: SharedPacer | None = None,
) -> Session:
    """Open a reader and a writer that share one connection. Sends nothing.

    Arguments are those of `open_reader()`, except that `trust_env` is
    always off, as for a writer. `max_attempts` applies to reads only. An
    unusable argument raises `ReadError` with kind `invalid`.
    """
    reader = _reader.open_reader(
        token=token,
        notion_version=notion_version,
        timeout_seconds=timeout_seconds,
        max_attempts=max_attempts,
        min_interval_seconds=min_interval_seconds,
        on_request=on_request,
        request_budget=request_budget,
        shared_pacer=shared_pacer,
    )
    return Session(reader)
