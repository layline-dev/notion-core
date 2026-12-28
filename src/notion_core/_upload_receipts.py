"""Checks on file upload receipts and on media attached in a write."""

import re
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from notion_core._checks import holds_token, is_object_id
from notion_core._responses import (
    check_request_status,
    check_terminal,
    is_object,
    malformed,
)


def expiry(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(
        r"[0-9]{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:[0-5]\d)", value
    ):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    raise malformed("Invalid expiry timestamp.")


def file_upload(response: object, token: str, target: str) -> dict[str, Any]:
    item = upload_identity(response, token, target)
    checked_upload_progress(item)
    return item


def upload_identity(response: object, token: str, target: str | None) -> dict[str, Any]:
    # A safe ID permits reconciliation even if the rest of the receipt is bad.
    if not is_object(response, "file_upload"):
        raise malformed("Expected a file upload.")
    uid = response.get("id")
    if (
        not is_object_id(uid)
        or holds_token(uid, token)
        or (target is not None and UUID(uid) != UUID(target))
    ):
        raise malformed("Invalid or mismatched file upload.")
    return response


def checked_upload_progress(item: dict[str, Any]) -> tuple[int, int] | None:
    check_request_status(item)
    check_terminal(item)
    length = item.get("content_length")
    if item.get("status") not in ("pending", "uploaded", "expired", "failed") or (
        length is not None and (type(length) is not int or length < 0)
    ):
        raise malformed("Invalid file upload metadata.")
    expiry(item.get("expiry_time"))
    if type(item.get("in_trash", False)) is not bool:
        raise malformed("Invalid upload trash state.")
    if "number_of_parts" not in item:
        return None
    parts = item["number_of_parts"]
    if isinstance(parts, dict):
        total, sent = parts.get("total"), parts.get("sent")
        if type(total) is int and type(sent) is int and 0 <= sent <= total:
            if item["status"] == "uploaded" and sent != total:
                raise malformed("Uploaded file has unsent parts.")
            return total, sent
    raise malformed("Invalid upload progress.")


def attachment(data: object, expected: str) -> None:
    # Hosted URLs are temporary; their presence cannot prove file identity.
    if not isinstance(data, dict) or "external" in data:
        raise ValueError
    if data.get("type") == "file_upload" and "file" not in data:
        upload = data.get("file_upload")
        if isinstance(upload, dict):
            uid = upload.get("id")
            if is_object_id(uid) and UUID(uid) == UUID(expected):
                return
    if data.get("type") == "file" and "file_upload" not in data:
        hosted = data.get("file")
        if isinstance(hosted, dict):
            expiry(hosted.get("expiry_time"))
            url = hosted.get("url")
            if not isinstance(url, str) or re.search(r"[\s\x00-\x1f\x7f-\x9f]", url):
                raise ValueError
            # urlsplit caches its input. Keep signed paths and queries out of it.
            origin = re.match(r"https://[^/?#]+", url)
            if origin and "@" not in origin[0] and not origin[0].endswith(":"):
                parsed = urlsplit(origin[0])
                # Accessing .port validates both syntax and range.
                if parsed.hostname and parsed.port != 0:
                    return
    raise ValueError
