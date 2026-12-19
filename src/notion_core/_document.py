"""Per-call assembly of a bounded, anchored document."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from notion_core import _checks, _responses
from notion_core._errors import ReadError
from notion_core.document import Block, Document, DocumentIssue

if TYPE_CHECKING:
    from notion_core._reader import Reader, _Batch

_Raw = dict[str, Any]
_Path = tuple[int, ...] | tuple[str, int]
_PAGED = {"title", "rich_text", "people", "relation"}
_UNAVAILABLE = ("unsupported", "incomplete", "unavailable", "truncated")
_REFERENCES = {"child_page", "child_database", "link_to_page"}
_TEXT_CONTAINERS = {
    "paragraph",
    "bulleted_list_item",
    "numbered_list_item",
    "to_do",
    "toggle",
    "heading_1",
    "heading_2",
    "heading_3",
    "callout",
    "quote",
    "template",
}
_CONTAINERS = _TEXT_CONTAINERS | {"column_list", "column", "table", "synced_block"}
_LEAVES = {
    "table_row",
    "equation",
    "code",
    "image",
    "file",
    "video",
    "audio",
    "pdf",
    "bookmark",
    "embed",
    "link_preview",
    "divider",
    "table_of_contents",
    "breadcrumb",
}
_INVALID = "Invalid document response."


def _require(condition: bool) -> None:
    if not condition:
        raise _responses.malformed(_INVALID)


def _require_complete(raw: _Raw) -> None:
    _require(raw.get("has_more", False) is False)
    _require(raw.get("incomplete_reason") is None)
    _require(raw.get("next_cursor") is None and raw.get("next_url") is None)


def _timestamp(value: object) -> bool:
    if not isinstance(value, str) or "T" not in value:
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _anchor(
    page: _Raw, requested: str, token: str
) -> tuple[tuple[object, ...], set[str]]:
    _require_complete(page)
    identity = page.get("id")
    _require(_checks.is_object_id(identity) and UUID(identity) == UUID(requested))
    _require(isinstance(page.get("properties"), dict))
    _require(_timestamp(page.get("last_edited_time")))
    flags = ("archived", "in_trash", "is_archived", "is_locked")
    _require(all(isinstance(page.get(key, False), bool) for key in flags))
    # Validate both entire responses independently of expansion budgets.
    seen: set[str] = set()
    unavailable: set[str] = set()
    for prop in page["properties"].values():
        _require(isinstance(prop, dict))
        key = _property_id(prop, token)
        _require(key not in seen)
        seen.add(key)
        if _unavailable(prop):
            unavailable.add(key)
    state = (page["last_edited_time"], *(page.get(key) for key in flags))
    return state, unavailable


def _kind(raw: _Raw) -> str:
    kind = raw.get("type")
    if not isinstance(kind, str) or not kind.strip():
        raise _responses.malformed(_INVALID)
    return kind


def _spans(values: Any) -> str:
    _require(isinstance(values, list))
    parts = []
    for span in values:
        _require(isinstance(span, dict) and isinstance(span.get("plain_text"), str))
        parts.append(span["plain_text"])
    return "".join(parts)


def _validate_values(kind: str, values: Any) -> None:
    if kind in ("title", "rich_text"):
        _spans(values)
        return
    _require(isinstance(values, list))
    for item in values:
        _require(isinstance(item, dict) and _checks.is_object_id(item.get("id")))
        if kind == "people":
            _require(item.get("object", "user") in ("user", "group"))


def _property_id(prop: _Raw, token: str) -> str:
    try:
        return _checks.property_id(prop.get("id"), token)
    except ReadError:
        pass
    raise _responses.malformed(_INVALID)


def _unavailable(prop: _Raw) -> bool:
    # Inspect explicit result flags, including those inside rollups, without
    # decoding values or inferring whether a provider calculation was correct.
    pending = [prop]
    unavailable = False
    while pending:
        current = pending.pop()
        kind = _kind(current)
        _responses.check_request_status(current)
        more = current.get("has_more", False)
        _require(isinstance(more, bool) and current.get("next_cursor") is None)
        _require(current.get("next_url") is None)
        if kind in _UNAVAILABLE or current.get("incomplete_reason") is not None:
            unavailable = True
            # A placeholder may omit its payload, but present results still
            # carry completion flags. Follow only explicit result containers.
            value = current.get(kind)
            if kind in ("formula", "rollup") and isinstance(value, dict):
                pending.append(value)
            elif kind == "array" and isinstance(value, list):
                pending.extend(v for v in value if isinstance(v, dict))
            continue
        _require(kind in current)
        value = current[kind]
        if kind in _PAGED:
            _validate_values(kind, value)
            if current is prop:
                continue
        if more:
            unavailable = True
        if kind in ("formula", "rollup"):
            _require(isinstance(value, dict))
            pending.append(value)
        elif kind == "array":
            _require(
                isinstance(value, list) and all(isinstance(v, dict) for v in value)
            )
            pending.extend(value)
    return unavailable


def _property_batch(batch: _Batch, key: str, kind: str) -> list[_Raw]:
    envelope, items = batch
    meta = envelope.get("property_item")
    if envelope.get("type") != "property_item" or not isinstance(meta, dict):
        raise _responses.malformed(_INVALID)
    _require(meta.get("id") == key and meta.get("type") == kind)
    _require(isinstance(meta.get(kind, {}), dict))
    _responses.check_request_status(meta)
    more = envelope["has_more"]
    _require(meta.get("has_more", more) is more)
    _require(
        meta.get("next_cursor", envelope.get("next_cursor"))
        == envelope.get("next_cursor")
    )
    _require(more or meta.get("next_url") is None)
    _require(meta.get("incomplete_reason") is None)
    values = []
    for item in items:
        _responses.check_request_status(item)
        _require(item.get("id") == key and item.get("type") == kind)
        _require_complete(item)
        _require(kind in item)
        values.append(item[kind])
    _validate_values(kind, values)
    return values


def _boundary(kind: str, data: _Raw) -> str | None:
    if kind in _REFERENCES:
        return kind
    if kind == "synced_block":
        _require("synced_from" in data)
        source = data["synced_from"]
        if source is not None:
            _require(
                isinstance(source, dict)
                and source.get("type") == "block_id"
                and _checks.is_object_id(source.get("block_id"))
            )
            return "synced_copy"
    return None


def _display(kind: str, data: _Raw, boundary: str | None) -> str:
    if boundary:
        return f"[{boundary}]"
    if kind == "table_row":
        _require(isinstance(data.get("cells"), list))
        return "\t".join(_spans(cell) for cell in data["cells"])
    if kind == "equation":
        expression = data.get("expression")
        if not isinstance(expression, str):
            raise _responses.malformed(_INVALID)
        return expression
    if kind not in _CONTAINERS and kind not in _LEAVES:
        return "[unsupported]" if kind == "unsupported" else "[unknown]"
    if kind in _TEXT_CONTAINERS or kind == "code":
        _require("rich_text" in data)
    lines = [_spans(data[key]) for key in ("rich_text", "caption") if key in data]
    return "\n".join(lines) if lines else f"[{kind}]"


@dataclass(repr=False)
class _Node:
    raw: _Raw
    parent: str
    boundary: str | None
    display: str
    gap: str | None


def _node(raw: _Raw, parent: str, top: bool, seen: set[UUID], token: str) -> _Node:
    _responses.check_request_status(raw)
    _require_complete(raw)
    key = raw.get("id")
    _require(_checks.is_object_id(key) and not _checks.holds_token(key, token))
    identity = UUID(key)
    _require(identity not in seen)
    seen.add(identity)
    owner = raw.get("parent")
    field_name = "page_id" if top else "block_id"
    if not isinstance(owner, dict) or owner.get("type") != field_name:
        raise _responses.malformed(_INVALID)
    owner_id = owner.get(field_name)
    if not _checks.is_object_id(owner_id) or UUID(owner_id) != UUID(parent):
        raise _responses.malformed(_INVALID)
    kind = _kind(raw)
    _require(
        isinstance(raw.get(kind), dict) and isinstance(raw.get("has_children"), bool)
    )
    boundary = _boundary(kind, raw[kind])
    gap = None
    if kind == "unsupported":
        gap = "unsupported"
    elif not boundary and raw["has_children"] and kind not in _CONTAINERS:
        gap = "unknown_container"
    return _Node(raw, owner_id, boundary, _display(kind, raw[kind], boundary), gap)


@dataclass(repr=False)
class _Assembly:
    reader: Reader
    page_id: str
    partial: bool
    depth: int
    blocks_left: int
    requests_left: int
    issues: list[DocumentIssue] = field(default_factory=list)
    stopped: bool = False

    def gap(self, reason: str, key: str, path: _Path) -> None:
        if not self.partial:
            raise ReadError("incomplete", "Document content is incomplete.")
        self.issues.append(DocumentIssue(reason, key, path))

    def stop(self, reason: str, key: str, path: _Path) -> None:
        self.gap(reason, key, path)
        self.gap("remainder", self.page_id, ())
        self.stopped = True

    def fetch(self, batches: Iterator[_Batch], key: str, path: _Path) -> _Batch | None:
        # Only called for a first page or after a checked continuation. Each
        # advance reaches _send once, regardless of retries or result count.
        if not self.requests_left:
            self.stop("max_requests", key, path)
            return None
        self.requests_left -= 1
        try:
            batch = next(batches)
        except ReadError as exc:
            # Only a property or non-root child list has a nonempty path.
            if not (
                self.partial
                and path
                and (exc.kind, exc.status) in (("denied", 403), ("missing", 404))
            ):
                raise
            self.gap(exc.kind, key, path)
            return None
        envelope, _ = batch
        _require(envelope.get("incomplete_reason") is None)
        _require(envelope["has_more"] or envelope.get("next_url") is None)
        return batch

    def properties(self, fields: _Raw, unavailable: set[str]) -> _Raw:
        result: _Raw = {}
        for index, (name, prop) in enumerate(fields.items()):
            key = prop["id"]
            path = ("properties", index)
            if key in unavailable:
                self.gap("unavailable_property", key, path)
                continue
            kind = prop["type"]
            if kind not in _PAGED or (
                not prop.get("has_more") and len(prop[kind]) < 25
            ):
                result[name] = prop
                continue
            batches = self.reader._property_batches(self.page_id, key)
            values = []
            while (batch := self.fetch(batches, key, path)) is not None:
                values.extend(_property_batch(batch, key, kind))
                if not batch[0]["has_more"]:
                    result[name] = prop | {kind: values, "has_more": False}
                    break
            if self.stopped:
                break
        return result

    def tree(self) -> tuple[Block, ...]:
        if self.stopped:
            return ()
        seen = {UUID(self.page_id)}
        pending: list[tuple[str, tuple[int, ...]]] = [(self.page_id, ())]
        # Parents enter the mapping before descendants. Freeze in reverse so
        # no recursive calls or copies of descendant subtrees are needed.
        groups: dict[str, list[_Node]] = {}
        while pending and not self.stopped:
            key, path = pending.pop()
            siblings: list[_Node] = []
            groups[key] = siblings
            batches = self.reader._child_batches(key)
            while True:
                if not self.blocks_left:
                    self.stop("max_blocks", key, path)
                    break
                batch = self.fetch(batches, key, path)
                if batch is None:
                    break
                envelope, items = batch
                _require(envelope.get("type", "block") == "block")
                checked = [
                    _node(raw, key, not path, seen, self.reader._token) for raw in items
                ]
                for node in checked:
                    if not self.blocks_left:
                        self.stop("max_blocks", key, path)
                        break
                    if node.gap:
                        self.gap(node.gap, node.raw["id"], (*path, len(siblings)))
                    siblings.append(node)
                    self.blocks_left -= 1
                if self.stopped or not envelope["has_more"]:
                    break
            if self.stopped:
                break
            descend = []
            for index, node in enumerate(siblings):
                if node.boundary or node.gap or not node.raw["has_children"]:
                    continue
                child = node.raw["id"]
                location = (*path, index)
                if len(location) == self.depth:
                    self.gap("max_depth", child, location)
                else:
                    descend.append((child, location))
            pending.extend(reversed(descend))
        frozen: dict[str, tuple[Block, ...]] = {}
        for key, siblings in reversed(groups.items()):
            frozen[key] = tuple(
                Block(
                    node.raw["id"],
                    node.parent,
                    node.raw["type"],
                    frozen.get(node.raw["id"], ()),
                    node.boundary,
                    json.dumps(node.raw),
                    node.display,
                )
                for node in siblings
            )
        return frozen[self.page_id]


def read(
    reader: Reader, page_id: str, partial: bool, depth: int, blocks: int, requests: int
) -> Document:
    if (
        not isinstance(partial, bool)
        or any(type(n) is not int or n < 1 for n in (depth, blocks, requests))
        or requests < 3
    ):
        raise _checks.invalid("Invalid document options.")
    # Preserve the caller's spelling without subclass formatting or hashing.
    if isinstance(page_id, str):
        page_id = str.__str__(page_id)
    # Charge both anchors up front; expansion cannot spend the final read.
    assembly = _Assembly(reader, page_id, partial, depth, blocks, requests - 2)
    page = reader.get_page(page_id)
    anchor, unavailable = _anchor(page, page_id, reader._token)
    properties = assembly.properties(page["properties"], unavailable)
    tree = assembly.tree()
    final, _ = _anchor(reader.get_page(page_id), page_id, reader._token)
    if final != anchor:
        raise ReadError("incomplete", "Page changed during document read.")
    return Document(
        page["id"],
        tree,
        tuple(assembly.issues),
        json.dumps(page),
        json.dumps(properties),
    )
