"""Checks on what Notion sends back, made before anything is returned.

A list response is checked in full, and its cursor with it, before any of
its items is yielded. A caller that has seen an item can therefore rely on
the batch it came from being well formed.
"""

import re
from datetime import datetime
from typing import Any, TypeGuard
from urllib.parse import urlsplit
from uuid import UUID

from notion_core._checks import holds_token, is_object_id
from notion_core._errors import ReadError


def malformed(message: str) -> ReadError:
    return ReadError("malformed", message)


def is_object(response: object, expected: str) -> TypeGuard[dict[str, Any]]:
    return isinstance(response, dict) and response.get("object") == expected


def single(response: object, expected: str) -> dict[str, Any]:
    """A single-object response whose `object` is `expected`."""
    if not is_object(response, expected):
        raise malformed(f"Notion's answer is not a {expected} object.")
    check_request_status(response)
    return response


def check_terminal(response: dict[str, Any]) -> None:
    """Native content receipts must not advertise unfinished work."""
    if response.get("has_more", False) is not False or any(
        response.get(field) is not None
        for field in ("next_cursor", "next_url", "incomplete_reason")
    ):
        raise malformed("Expected a terminal response.")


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


def block(
    response: object,
    token: str,
    *,
    target: str | None = None,
    expected: str | None = None,
) -> dict[str, Any]:
    item = single(response, "block")
    check_terminal(item)
    uid = item.get("id")
    kind = item.get("type")
    if (
        not is_object_id(uid)
        or holds_token(uid, token)
        or (target is not None and UUID(uid) != UUID(target))
        or not isinstance(kind, str)
        or not kind.strip()
        or kind in ("parent", "request_status", "created_by", "last_edited_by")
        or not isinstance(item.get(kind), dict)
        or (expected is not None and kind != expected)
    ):
        raise malformed("Invalid or mismatched block.")
    for flag in ("has_children", "archived", "in_trash"):
        if flag in item and not isinstance(item[flag], bool):
            raise malformed("Invalid block flag.")
    if (
        "archived" in item
        and item.get("in_trash", item["archived"]) != item["archived"]
    ):
        raise malformed("Contradictory block flags.")
    return item


def appended(
    response: object,
    token: str,
    parent_id: str,
    children: list[dict[str, Any]],
    after: str | None,
) -> dict[str, Any]:
    envelope = single(response, "list")
    check_terminal(envelope)
    items = envelope.get("results")
    if (
        not isinstance(items, list)
        or len(items) != len(children)
        or envelope.get("type", "block") != "block"
    ):
        raise malformed("Incomplete block receipt.")
    seen = {UUID(parent_id)}
    if after is not None:
        seen.add(UUID(after))
    parent_kind = None
    for item, child in zip(items, children, strict=True):
        kind = child["type"]
        block(item, token, expected=kind)
        if kind in ("image", "file"):
            attachment(item[kind], child[kind]["file_upload"]["id"])
        if child[kind].get("children") and item.get("has_children") is False:
            raise malformed("Appended block contradicts supplied children.")
        uid = UUID(item["id"])
        parent = item.get("parent")
        if uid in seen or not isinstance(parent, dict):
            raise malformed("Invalid appended block identity.")
        seen.add(uid)
        key = parent.get("type")
        if (
            key not in ("page_id", "block_id")
            or set(parent) != {"type", key}
            or not is_object_id(parent[key])
            or UUID(parent[key]) != UUID(parent_id)
            or (parent_kind is not None and key != parent_kind)
        ):
            raise malformed("Invalid appended block parent.")
        parent_kind = key
    return envelope


def batch(
    response: object,
    item_type: str,
    seen: set[str],
    token: str,
    *,
    skip: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """The `item_type` items of one list response, and the next cursor.

    Every item must be an object whose `object` is `item_type`, or `skip`,
    which is left out. `seen` holds the cursors already followed in this
    traversal; the new cursor is added to it. A cursor seen before means
    Notion is sending the traversal in a loop. A cursor holding the token, as
    given or once percent-decoded, is refused: it would go into the next
    request, and httpx logs request lines.
    """
    if not is_object(response, "list"):
        raise malformed("Notion's answer is not a list.")
    results = response.get("results")
    if not isinstance(results, list):
        raise malformed("Notion's list has no results array.")
    has_more = response.get("has_more")
    if not isinstance(has_more, bool):
        raise malformed("Notion's list has no has_more flag.")
    items: list[dict[str, Any]] = []
    for item in results:
        kind = item.get("object") if isinstance(item, dict) else None
        if kind == item_type:
            items.append(item)
        # Equality only, never hashing: `object` can be any JSON value. A
        # missing one must not pass as `skip` when `skip` is None.
        elif not isinstance(kind, str) or kind != skip:
            raise malformed(f"Notion's list holds an item that is not a {item_type}.")
    check_request_status(response)
    cursor = response.get("next_cursor")
    if not has_more:
        if cursor is not None:
            raise malformed("Notion's list ends but still has a next_cursor.")
        return items, None
    if not isinstance(cursor, str) or not cursor:
        raise malformed("Notion's list has more results but no next_cursor.")
    if not _encodable(cursor):
        # It would fail to encode in the next request, after this batch.
        raise malformed("Notion's list has a next_cursor that cannot be sent.")
    if cursor in seen:
        raise malformed("Notion's list repeats a cursor already followed.")
    if holds_token(cursor, token):
        raise malformed("Notion's list has a next_cursor that holds the token.")
    seen.add(cursor)
    return items, cursor


def _encodable(text: str) -> bool:
    # A lone surrogate is a valid str but has no UTF-8 form.
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def check_request_status(response: dict[str, Any]) -> None:
    """Check the top-level `request_status` of an answer, if it has one.

    When present, it must indicate completion and must not contain a
    non-null `incomplete_reason`. Notion marks an answer it could not finish
    (for example a query that hit a result limit) as incomplete; treating it
    as a full answer would silently drop the rest.
    """
    if "request_status" not in response:
        return
    status = response["request_status"]
    if not isinstance(status, dict):
        raise malformed("Notion's request_status is not an object.")
    if status.get("type") == "incomplete":
        raise ReadError("incomplete", "Notion could not complete this request.")
    if status.get("type") != "complete" or status.get("incomplete_reason") is not None:
        raise malformed("Notion's request_status is not understood.")
