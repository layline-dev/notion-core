"""Synchronous page writes. A write is never replayed."""

import contextlib
from collections.abc import Callable, Mapping, Sequence
from types import TracebackType
from typing import Any
from uuid import UUID

from notion_core import (
    _block_receipts,
    _checks,
    _failures,
    _provisioning,
    _reader,
    _requests,
    _resource_receipts,
    _upload_receipts,
    _uploads,
    _write_requests,
)
from notion_core import _write_payloads as _payloads
from notion_core._errors import ReadError
from notion_core._requests import RequestCounters
from notion_core._structure_writes import StructureWrites
from notion_core._write_errors import WriteError, _Outcome, write_failure
from notion_core.media import UploadReference
from notion_core.pacing import SharedPacer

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


class Writer(StructureWrites):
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
                page = _resource_receipts.page(
                    result, target, session._token, terminal=True
                )
                _upload_receipts.attachment(page.get("cover"), uid)
                return page

            return self._write(
                lambda: session._sdk.pages.update(page_id=target, cover=data),
                receipt,
                attachments={uid},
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
            target = _write_requests.page_parent(parent, session._token)
            body: dict[str, Any] = {
                "parent": target,
                "properties": _write_requests.page_properties(raw_properties),
            }
            if template_id is not None:
                body["template"] = _payloads.template(
                    target, template_id, children, session._token
                )
                _provisioning.check_token(body["properties"], session._token)
            elif children is not None:
                body["children"] = _payloads.children(children)
            _payloads.check_size(body)
            attachments = _write_requests.attachment_ids(body, session._token)
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:

            def receipt(result: object) -> dict[str, Any]:
                require_parent = "children" in body or "template" in body
                check_content = require_parent or bool(attachments)
                page = _resource_receipts.page(
                    result, target, session._token, terminal=check_content
                )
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
            properties = _write_requests.page_properties(raw_properties)
            body = {"properties": properties}
            _payloads.check_size(body)
            attachments = _write_requests.attachment_ids(body, self._session._token)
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
                lambda result: _resource_receipts.page(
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
            body = _write_requests.append_body(
                target, items, after, session._settings.notion_version
            )
            attachments = _write_requests.attachment_ids(body, session._token)
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:
            return self._write(
                lambda: session._sdk.blocks.children.append(target, **body),
                lambda result: _block_receipts.appended(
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
                lambda result: _block_receipts.block(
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
                page = _resource_receipts.page(
                    result, target, session._token, terminal=True
                )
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
                failure = write_failure(result.error)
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
