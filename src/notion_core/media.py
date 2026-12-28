"""Detached upload references and placement payloads. No clock or network I/O."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from notion_core import _checks, _write_payloads

__all__ = ["UploadReference", "image_block", "file_block", "files_entry", "page_cover"]


@dataclass(frozen=True, slots=True)
class UploadReference:
    """A completed upload, not proof of attachment. Use only trusted state."""

    id: str
    expiry_time: datetime | None = None

    def __post_init__(self) -> None:
        if not _checks.is_object_id(self.id):
            raise ValueError
        object.__setattr__(self, "id", str.__str__(self.id))
        if self.expiry_time is not None and (
            not isinstance(self.expiry_time, datetime)
            or self.expiry_time.utcoffset() is None
        ):
            raise ValueError

    def is_expired(self, *, at: datetime) -> bool:
        """Whether a known deadline has passed at the given aware instant."""
        if not isinstance(at, datetime) or at.utcoffset() is None:
            raise ValueError
        # Same-zone wall-clock comparisons ignore fold during a repeated hour.
        return self.expiry_time is not None and at.astimezone(
            UTC
        ) >= self.expiry_time.astimezone(UTC)


def page_cover(upload: UploadReference) -> dict[str, Any]:
    """The `cover` value that shows an upload. Anything else is `ValueError`."""
    if type(upload) is not UploadReference:
        raise ValueError
    return {"type": "file_upload", "file_upload": {"id": upload.id}}


def files_entry(upload: UploadReference, *, name: str | None = None) -> dict[str, Any]:
    """One entry for a files property, optionally with a display `name`."""
    entry = page_cover(upload)
    if name is not None:
        entry["name"] = _write_payloads.filename(name)
    return entry


def _block(kind: str, upload: UploadReference, caption: str | None) -> dict[str, Any]:
    data = page_cover(upload)
    if caption is not None:
        text = _write_payloads._string(caption)
        data["caption"] = [{"type": "text", "text": {"content": text}}]
    return {"object": "block", "type": kind, kind: data}


def image_block(
    upload: UploadReference, *, caption: str | None = None
) -> dict[str, Any]:
    """An image block showing an upload, with an optional plain caption."""
    return _block("image", upload, caption)


def file_block(
    upload: UploadReference, *, caption: str | None = None
) -> dict[str, Any]:
    """A file block showing an upload, with an optional plain caption."""
    return _block("file", upload, caption)
