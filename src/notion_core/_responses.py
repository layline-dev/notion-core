"""Checks on what Notion sends back, made before anything is returned.

A list response is checked in full, and its cursor with it, before any of
its items is yielded. A caller that has seen an item can therefore rely on
the batch it came from being well formed.
"""

from typing import Any, TypeGuard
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
    cursor = next_cursor(response, has_more, seen, token)
    if not has_more:
        check_terminal_metadata(response)
        descriptor = response.get("property_item")
        if item_type == "property_item" and isinstance(descriptor, dict):
            check_request_status(descriptor)
            check_terminal_metadata(descriptor)
    # Each item describes only itself, so it must be complete on every page;
    # the list and its property descriptor may advertise more until the last.
    # On the last page the list is checked first, as it always was.
    for item in items:
        check_request_status(item)
        check_terminal_metadata(item)
    return items, cursor


def check_terminal_metadata(value: dict[str, Any]) -> None:
    # Only the immediate metadata describes this batch, not nested property values.
    check_terminal(value)
    if any(value.get(key, False) is not False for key in ("partial", "is_partial")):
        raise malformed("Notion's answer indicates partial results.")


def next_cursor(
    response: dict[str, Any], has_more: bool, seen: set[str], token: str
) -> str | None:
    check_request_status(response)
    cursor = response.get("next_cursor")
    if not has_more:
        if cursor is not None:
            raise malformed("Notion's list ends but still has a next_cursor.")
        return None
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
    return cursor


def identity(value: object, token: str, expected: str | None = None) -> UUID:
    if not is_object_id(value) or holds_token(value, token):
        raise malformed("Invalid resource ID.")
    uid = UUID(value)
    if expected is not None and uid != UUID(expected):
        raise malformed("Resource ID does not match the request.")
    return uid


def parent_uuid(
    item: dict[str, Any], key: str, token: str, expected: str | None
) -> UUID:
    parent = item.get("parent")
    if (
        not isinstance(parent, dict)
        or set(parent) != {"type", key}
        or parent["type"] != key
    ):
        raise malformed("Missing or ambiguous resource parent.")
    uid = identity(parent[key], token, expected)
    if key in item:
        identity(item[key], token, parent[key])
    return uid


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
