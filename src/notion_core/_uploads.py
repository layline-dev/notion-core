"""Bounded, sequential file transfer. No acquisition, rewind or retry."""

import re
from collections.abc import Callable
from datetime import datetime
from functools import partial
from io import BytesIO
from typing import TYPE_CHECKING, Any, Protocol

from notion_core import _upload_receipts, _write_payloads
from notion_core.media import UploadReference

if TYPE_CHECKING:
    from notion_core.writes import Writer

_SINGLE = 20 * 1024**2
_PART = 10 * 1024**2
_MAX = 5 * 1024**3
_TYPE = r"[a-zA-Z0-9][a-zA-Z0-9!#$&^_.+-]{0,126}"


class Stream(Protocol):
    def read(self, n: int, /) -> bytes: ...


def _size(stream: Any, size: int | None) -> int:
    if size is not None:
        if type(size) is not int or not 1 <= size <= _MAX:
            raise ValueError
        # A single send is checked in full before create. For multipart,
        # detect a bad declaration early when the stream advertises seeking.
        if size <= _SINGLE or not getattr(stream, "seekable", lambda: False)():
            return size
    start = stream.tell()
    if type(start) is not int or start < 0:
        raise ValueError
    try:
        stream.seek(0, 2)
        end = stream.tell()
    finally:
        stream.seek(start)
    if type(end) is not int or stream.tell() != start:
        raise ValueError
    remaining = end - start
    if not 1 <= remaining <= _MAX or (size is not None and size != remaining):
        raise ValueError
    return remaining


def _read(stream: Stream, count: int, final: bool) -> bytes:
    # Short reads are allowed; a zero read is EOF, not a retry signal.
    data = bytearray()
    while len(data) < count:
        remaining = count - len(data)
        piece = stream.read(remaining)
        if type(piece) is not bytes or not 0 < len(piece) <= remaining:
            raise ValueError
        data.extend(piece)
    if final:
        extra = stream.read(1)
        if type(extra) is not bytes or extra:
            raise ValueError
    return bytes(data)


class Upload:
    """Keep only safe reconciliation metadata across attempts."""

    def __init__(self, writer: "Writer") -> None:
        self.writer = writer
        self.stage = "validate"
        self.uid: str | None = None
        self.number: int | None = None
        self.deadline: datetime | None = None

    def _current(self) -> None:
        if (
            self.deadline is not None
            and self.writer._session._runtime.now() >= self.deadline
        ):
            raise ValueError

    def _step(
        self,
        stage: str,
        send: Callable[[], object],
        expected: str,
        sent: int,
        progress: tuple[int, int],
    ) -> None:
        self.stage = stage

        def receipt(result: object) -> dict[str, Any]:
            item = _upload_receipts.upload_identity(
                result, self.writer._session._token, self.uid
            )
            if self.uid is None:
                self.uid = item["id"]
            reported = _upload_receipts.checked_upload_progress(item)
            if item["status"] != expected or item.get("in_trash"):
                raise ValueError
            # Single sends declare no multipart count; zero multipart work is valid.
            if reported is not None and reported != progress:
                if progress[0] != 1 or reported != (0, 0):
                    raise ValueError
            length = item.get("content_length")
            if length is not None and length != sent:
                raise ValueError
            if "part_number" in item:
                part = item["part_number"]
                if (
                    self.number is None
                    or type(part) not in (int, str)
                    or str(part) != str(self.number)
                ):
                    raise ValueError
            if "expiry_time" in item:
                deadline = _upload_receipts.expiry(item["expiry_time"])
                if deadline is not None or expected == "uploaded":
                    self.deadline = deadline
            self._current()
            return item

        self.writer._write(send, receipt, before_send=self._current)

    def run(
        self, stream: Stream, filename: str, content_type: str, size: int | None
    ) -> UploadReference:
        name = _write_payloads.filename(filename)
        mime = _write_payloads._bounded_string(content_type, 255)
        if not re.fullmatch(f"{_TYPE}/{_TYPE}", mime):
            raise ValueError
        total = _size(stream, size)
        multi = total > _SINGLE
        chunk = _PART if multi else total
        parts = (total + chunk - 1) // chunk
        if parts > 1000:
            raise ValueError
        options: dict[str, Any] = {
            "mode": "multi_part" if multi else "single_part",
            "filename": name,
            "content_type": mime,
        }
        if multi:
            options["number_of_parts"] = parts
        api = self.writer._session._sdk.file_uploads
        # Preflight the first part (the entire file for a single send).
        self.stage = "read"
        self.number = 1 if multi else None
        data = _read(stream, chunk, not multi)
        self.number = None
        try:
            self._step(
                "create", partial(api.create, **options), "pending", 0, (parts, 0)
            )
            uid = self.uid
            if uid is None:
                raise ValueError
        except BaseException:
            # A retained create error keeps this frame alive via its traceback.
            del data
            raise
        sent = 0
        for index in range(1, parts + 1):
            self.number = index if multi else None
            if index > 1:
                self.stage = "read"
                data = _read(stream, min(chunk, total - sent), index == parts)
            sent += len(data)
            # HTTP request cycles may outlive the send. Release the payload
            # immediately, even on failure, without closing the caller's stream.
            with BytesIO(data) as part:
                data = b""
                form: dict[str, Any] = {"file": (name, part, mime)}
                if multi:
                    form["part_number"] = str(index)
                self._step(
                    "send",
                    partial(api.send, uid, **form),
                    "pending" if multi else "uploaded",
                    sent,
                    (parts, index),
                )
        if multi:
            self.number = None
            self._step(
                "complete", partial(api.complete, uid), "uploaded", sent, (parts, parts)
            )
        return UploadReference(uid, self.deadline)
