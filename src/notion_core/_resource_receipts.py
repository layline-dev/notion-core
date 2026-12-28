"""Checks on page, database, view and inventory receipts."""

from typing import Any
from uuid import UUID

from notion_core import _checks
from notion_core._responses import (
    check_terminal,
    check_terminal_metadata,
    identity,
    is_object,
    malformed,
    next_cursor,
    parent_uuid,
    single,
)


def page(
    result: object,
    target: dict[str, str] | str,
    token: str,
    *,
    terminal: bool = False,
) -> dict[str, Any]:
    received = single(result, "page")
    if terminal:
        check_terminal(received)
    returned_id = _checks.object_id(received.get("id"), "id", token)
    if isinstance(target, str):
        if UUID(returned_id) != UUID(target):
            raise ValueError
        return received
    parent = target
    if "parent" in received:
        actual = received["parent"]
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
    return received


def database_created(response: object, token: str, page_id: str) -> dict[str, Any]:
    item = single(response, "database")
    check_terminal(item)
    database = identity(item.get("id"), token)
    page = parent_uuid(item, "page_id", token, page_id)
    sources = item.get("data_sources")
    if not isinstance(sources, list) or len(sources) != 1:
        raise malformed("Expected exactly one initial source.")
    (source,) = sources
    if not isinstance(source, dict) or not isinstance(source.get("name"), str):
        raise malformed("Invalid initial source.")
    if "database_id" in item:
        identity(item["database_id"], token, item["id"])
    if source.get("object", "data_source") != "data_source":
        raise malformed("Unexpected initial source type.")
    uid = identity(source.get("id"), token)
    if "data_source_id" in source:
        identity(source["data_source_id"], token, source["id"])
    if len({uid, database, page}) != 3:
        raise malformed("Conflicting resource identities.")
    if "parent" in source:
        parent_uuid(source, "database_id", token, item["id"])
    if "database_id" in source:
        identity(source["database_id"], token, item["id"])
    if "data_source_id" in item:
        identity(item["data_source_id"], token, source["id"])
    return item


def view(
    response: object,
    token: str,
    *,
    target: str | None = None,
    database_id: str | None = None,
    data_source_id: str | None = None,
    layout: str | None = None,
    reference: bool = False,
    writing: bool = False,
    reserved: frozenset[UUID] = frozenset(),
) -> dict[str, Any]:
    item = single(response, "view")
    if reserved:  # Only linked creates reserve the page and source IDs.
        check_terminal_metadata(item)
    else:
        check_terminal(item)
    uid = identity(item.get("id"), token, target)
    if "view_id" in item:
        identity(item["view_id"], token, item["id"])
    if reference and "parent" not in item:
        database = identity(database_id, token)
        if "database_id" in item:
            identity(item["database_id"], token, database_id)
    else:
        database = parent_uuid(item, "database_id", token, database_id)
    kind = item.get("type")
    if (
        uid == database
        or uid in reserved
        or database in reserved
        or (layout is not None and kind != layout)
        or (writing and kind not in ("table", "board", "timeline"))
        or (
            (not reference or "type" in item)
            and (not isinstance(kind, str) or not kind.strip())
        )
        or ("name" in item and not isinstance(item["name"], str))
    ):
        raise malformed("Invalid view metadata.")
    if kind == "dashboard":
        if item.get("data_source_id") is not None:
            raise malformed("Unexpected dashboard source.")
    elif data_source_id is not None or "data_source_id" in item:
        source = identity(item.get("data_source_id"), token, data_source_id)
        if source in (uid, database):
            raise malformed("Conflicting view source.")
    return item


def inventory(
    response: object,
    token: str,
    seen: set[str],
    *,
    database_id: str | None = None,
    data_source_id: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], str | None]:
    if not isinstance(response, dict) or not isinstance(response.get("has_more"), bool):
        raise malformed("Expected a paginated inventory.")
    if (
        "next_cursor" not in response
        or response.get("incomplete_reason") is not None
        or response.get("next_url") is not None
    ):
        raise malformed("Invalid inventory pagination.")
    scope = "database_id" if database_id is not None else "data_source_id"
    if scope in response:
        identity(response[scope], token, database_id or data_source_id)
    cursor = next_cursor(response, response["has_more"], seen, token)
    if cursor is not None and not cursor.strip():
        raise malformed("Blank inventory cursor.")
    if database_id is not None:
        if (
            not is_object(response, "list")
            or response.get("type") != "view"
            or not isinstance(response.get("view"), dict)
            or "templates" in response
        ):
            raise malformed("Expected a view list.")
        items = response.get("results")
    else:
        if response.get("object", "list") != "list" or "results" in response:
            raise malformed("Expected a template inventory.")
        items = response.get("templates")
    if not isinstance(items, list):
        raise malformed("Missing inventory array.")
    for item in items:
        if database_id is not None:
            view(item, token, database_id=database_id, reference=True)
        else:
            if (
                not isinstance(item, dict)
                or item.get("object", "template") != "template"
                or not isinstance(item.get("name"), str)
                or not isinstance(item.get("is_default"), bool)
                or identity(item.get("id"), token) == identity(data_source_id, token)
            ):
                raise malformed("Invalid template reference.")
            if "data_source_id" in item:
                identity(item["data_source_id"], token, data_source_id)
    return response, items, cursor
