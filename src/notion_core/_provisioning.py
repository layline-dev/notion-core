"""Bounded payloads for initial schemas and source-scoped views only."""

from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote_to_bytes
from uuid import UUID

from notion_core import _checks, _write_payloads

_LAYOUTS = ("table", "board", "timeline")


def _snapshot(raw: Mapping[str, Any], token: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError
    body: dict[str, Any] = _write_payloads._snapshot(raw, provisioning=True)
    check_token(body, token)
    return body


def check_token(value: object, token: str) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            check_token(key, token)
            check_token(item, token)
    elif isinstance(value, list):
        for item in value:
            check_token(item, token)
    elif isinstance(value, str) and _checks.holds_token(value, token):
        raise ValueError


def database(
    page: str, title: str, initial: Mapping[str, Any], token: str
) -> dict[str, Any]:
    title = _write_payloads._string(title)
    if not title.strip():
        raise ValueError
    check_token(title, token)
    source = _snapshot(initial, token)
    properties = source.get("properties")
    if (
        set(source) != {"properties"}
        or not isinstance(properties, dict)
        or not properties
    ):
        raise ValueError
    for name, definition in properties.items():
        if not name.strip() or not isinstance(definition, dict) or not definition:
            raise ValueError
        if "relation" in definition or definition.get("type") == "relation":
            relation = definition["relation"]
            target = _checks.object_id(
                relation["data_source_id"], "data_source_id", token
            )
            direction = relation["type"]
            if (
                UUID(target) == UUID(page)
                or direction not in ("single_property", "dual_property")
                or set(relation) != {"data_source_id", "type", direction}
                or relation[direction] != {}
                or definition.get("type", "relation") != "relation"
            ):
                raise ValueError
    body = {
        "parent": {"type": "page_id", "page_id": page},
        "title": [{"type": "text", "text": {"content": title}}],
        "is_inline": False,
        "initial_data_source": source,
    }
    _write_payloads.check_size(body)
    return body


def _filter(node: object, token: str) -> None:
    if not isinstance(node, dict) or not node:
        raise ValueError
    for operator in ("and", "or"):
        if operator in node:
            children = node[operator]
            if not isinstance(children, list) or not children or len(node) != 1:
                raise ValueError
            for child in children:
                _filter(child, token)
            return
    if "property" in node or "timestamp" not in node:
        _checks.property_id(node.get("property"), token)


def _configuration(config: dict[str, Any], layout: str, token: str) -> None:
    if config["type"] != layout or layout not in _LAYOUTS:
        raise ValueError
    allowed = {"type", "properties"}
    if layout == "timeline":
        allowed.add("date_property_id")
        _checks.property_id(config.get("date_property_id"), token)
    else:
        allowed.add("group_by")
        if layout == "board" and "group_by" not in config:
            raise ValueError
    if set(config) - allowed or not isinstance(config.get("properties", []), list):
        raise ValueError
    seen: set[bytes] = set()
    for entry in config.get("properties", []):
        key = unquote_to_bytes(_checks.property_id(entry["property_id"], token))
        if key in seen:
            raise ValueError
        seen.add(key)
        if (
            set(entry) != {"property_id", "visible"}
            or type(entry["visible"]) is not bool
        ):
            raise ValueError
    if "group_by" in config:
        group = config["group_by"]
        _checks.property_id(group["property_id"], token)
        if set(group) - {
            "type",
            "property_id",
            "group_by",
            "sort",
            "hide_empty_groups",
        }:
            raise ValueError
        if group["type"] != "status" or group["group_by"] != "option":
            raise ValueError
        sort = group.get("sort")
        if (
            not isinstance(sort, dict)
            or set(sort) != {"type"}
            or sort["type"] not in ("manual", "ascending", "descending")
        ):
            raise ValueError
        if type(group.get("hide_empty_groups", False)) is not bool:
            raise ValueError


def view(raw: Mapping[str, Any], token: str, *, creating: bool) -> dict[str, Any]:
    # Only fields picked by the corresponding SDK method. Never forward
    # routing, credential, dashboard or implicit database creation options.
    body = _snapshot(raw, token)
    allowed = {"name", "filter", "sorts", "configuration"}
    if creating:
        allowed.add("type")
        if body["type"] not in _LAYOUTS or "name" not in body:
            raise ValueError
    if not body or set(body) - allowed or None in body.values():
        raise ValueError
    if "name" in body and not _write_payloads._string(body["name"]).strip():
        raise ValueError
    if "filter" in body:
        _filter(body["filter"], token)
    if not isinstance(body.get("sorts", []), list):
        raise ValueError
    for sort in body.get("sorts", []):
        _checks.property_id(sort["property"], token)
        if set(sort) != {"property", "direction"} or sort["direction"] not in (
            "ascending",
            "descending",
        ):
            raise ValueError
    if "configuration" in body:
        config = body["configuration"]
        _configuration(config, body.get("type", config["type"]), token)
    return body


def linked_view(
    parent_page_id: str,
    data_source_id: str,
    raw_view: Mapping[str, Any],
    after_block_id: str | None,
    token: str,
) -> tuple[dict[str, Any], frozenset[UUID]]:
    """Prepare one complete request and the identities its new IDs cannot reuse."""
    page = _checks.object_id(parent_page_id, "parent_page_id", token)
    source = _checks.object_id(data_source_id, "data_source_id", token)
    inputs = [UUID(page), UUID(source)]
    placement = {"parent": {"type": "page_id", "page_id": page}}
    if after_block_id is not None:
        anchor = _checks.object_id(after_block_id, "after_block_id", token)
        inputs.append(UUID(anchor))
        placement["position"] = {"type": "after_block", "block_id": anchor}
    reserved = frozenset(inputs)
    if len(reserved) != len(inputs):
        raise ValueError
    body = view(raw_view, token, creating=True)
    body.update(data_source_id=source, create_database=placement)
    _write_payloads.check_size(body)
    return body, reserved
