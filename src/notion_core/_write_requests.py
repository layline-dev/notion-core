"""Request bodies for page and block writes, built and checked before sending.

Shared by the writer and by bulk preparation; nothing here sends.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from notion_core import _checks
from notion_core import _write_payloads as _payloads


def page_parent(parent: Mapping[str, str], token: str) -> dict[str, str]:
    if not isinstance(parent, Mapping):
        raise ValueError
    ((raw_key, uid),) = parent.items()
    supported = ("page_id", "data_source_id")
    key = _payloads._bounded_string(raw_key, max(map(len, supported)))
    if key not in supported:
        raise ValueError
    return {key: _checks.object_id(uid, key, token)}


def page_properties(properties: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(properties, Mapping):
        raise ValueError
    snapshot: dict[str, Any] = _payloads._snapshot(properties)
    return snapshot


def attachment_ids(body: dict[str, Any], token: str) -> set[str]:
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


def append_body(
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
