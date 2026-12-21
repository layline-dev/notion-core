"""Strict checks only for reads with explicit property selection."""

import contextlib
import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any
from urllib.parse import unquote
from uuid import UUID

from notion_core import _checks, _responses
from notion_core._errors import ReadError
from notion_core._responses import malformed

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


def _safe(text: str, token: str) -> bool:
    # Only inspect the decoded form; never send it or use it for matching.
    decoded = unquote(text)
    return bool(text.strip()) and not (
        _CONTROL.search(text)
        or _CONTROL.search(decoded)
        or token in text
        or token in decoded
    )


def selection(value: object, token: str) -> list[str] | None:
    if value is None:
        return None
    # A custom sequence can quote its contents in any exception.
    with contextlib.suppress(Exception):
        if isinstance(value, Sequence) and not isinstance(value, str | bytes | Mapping):
            names: list[str] = []
            for item in value:
                if len(names) == 100 or not isinstance(item, str):
                    break
                name = str.__str__(item)
                if not _safe(name, token) or name in names:
                    break
                names.append(name)
            else:
                if names:
                    return names
    raise _checks.invalid("filter_properties must hold 1 to 100 distinct safe strings.")


_FLAGS = ("partial", "is_partial", "incomplete", "is_incomplete")
_METADATA = frozenset(
    {
        *_FLAGS,
        "id",
        "type",
        "object",
        "unsupported",
        "request_status",
        "has_more",
        "next_url",
        "next_cursor",
        "incomplete_reason",
    }
)


def _complete(data: dict[str, Any], *, batch: bool = False) -> None:
    _responses.check_request_status(data)
    if any(data.get(k, False) is not False for k in _FLAGS):
        raise malformed("Incomplete selected response.")
    if not batch:
        _responses.check_terminal(data)
    elif (
        data.get("incomplete_reason") is not None
        or data.get("next_url") is not None
        or (data["has_more"] and not data["next_cursor"].strip())
    ):
        # _responses.batch already checked the cursor type and loop history.
        raise malformed("Invalid selected query pagination.")


def _value(prop: object, token: str) -> None:
    if not isinstance(prop, dict):
        raise malformed("Expected a typed property.")
    _complete(prop)
    kind = prop.get("type")
    if (
        not isinstance(kind, str)
        or not re.fullmatch(r"[a-z][a-z0-9_]*", kind)
        or kind in _METADATA
        or kind not in prop
    ):
        raise malformed("Missing or invalid selected value.")
    value = prop[kind]
    # Follow typed results, not arbitrary provider fields. Like values.decode,
    # don't trust a capped preview without an explicit end marker.
    if kind in ("formula", "rollup"):
        _value(value, token)
        return
    if kind in ("relation", "people", "title", "rich_text", "array"):
        if not isinstance(value, list) or (
            (kind == "relation" or len(value) >= 25) and "has_more" not in prop
        ):
            raise malformed("Missing or possibly truncated selected array.")
    if isinstance(value, dict):
        _complete(value)
    elif isinstance(value, list):
        for item in value:
            if kind == "array":
                _value(item, token)
            elif isinstance(item, dict):
                _complete(item)
                if kind == "relation":
                    _responses._identity(item.get("id"), token)
            elif kind == "relation":
                raise malformed("Invalid selected relation.")


def page(
    item: dict[str, Any],
    selectors: list[str],
    token: str,
    *,
    target: str | None = None,
    source: str | None = None,
    bindings: dict[str, tuple[str, str]] | None = None,
) -> UUID:
    _complete(item)
    uid = _responses._identity(item.get("id"), token, target)
    if source is not None:
        parent = item.get("parent")
        if (
            not isinstance(parent, dict)
            or parent.get("type") != "data_source_id"
            or {"page_id", "block_id", "workspace"}.intersection(parent)
        ):
            raise malformed("Invalid query parent.")
        _responses._identity(parent.get("data_source_id"), token, source)
        if "database_id" in parent:
            _responses._identity(parent["database_id"], token)
    props = item.get("properties")
    if not isinstance(props, dict):
        raise malformed("Missing selected properties.")
    # A selector can match both the name and ID of one property, but never
    # two properties. Conversely two selectors must not alias one ID.
    wanted = set(selectors)
    found: set[str] = set()
    ids: set[str] = set()
    extra_ids: set[str] = set()
    for name, prop in props.items():
        raw = prop.get("id") if isinstance(prop, dict) else None
        matches = wanted.intersection((name, raw if isinstance(raw, str) else None))
        if not matches:
            if isinstance(raw, str):
                extra_ids.add(raw)
            continue
        if len(matches) != 1 or not found.isdisjoint(matches):
            raise malformed("Ambiguous selected property.")
        try:
            pid = _checks.property_id(raw, token)
        except ReadError:
            pid = None
        if pid is None or pid in ids or not _safe(pid, token):
            raise malformed("Invalid or duplicate selected property ID.")
        _value(prop, token)
        selector = matches.pop()
        if bindings is not None:
            binding = (pid, prop["type"])
            if bindings.setdefault(selector, binding) != binding:
                raise malformed("Selected property ID or type changed during query.")
        found.add(selector)
        ids.add(pid)
    if not ids.isdisjoint(extra_ids):
        raise malformed("Duplicate selected property ID.")
    if found != wanted:
        raise malformed("Missing selected property.")
    return uid


def checked(
    batches: Iterator[tuple[dict[str, Any], list[dict[str, Any]]]],
    selectors: list[str],
    token: str,
    source: str,
) -> Iterator[tuple[dict[str, Any], list[dict[str, Any]]]]:
    seen: set[UUID] = set()
    bindings: dict[str, tuple[str, str]] = {}
    for batch, items in batches:
        _complete(batch, batch=True)
        for item in items:
            uid = page(item, selectors, token, source=source, bindings=bindings)
            if uid in seen:
                raise malformed("Duplicate page in selected query.")
            seen.add(uid)
        yield batch, items
