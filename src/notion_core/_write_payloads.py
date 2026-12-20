"""Validate the small native content subset before pacing or dispatch."""

import json
from collections.abc import Iterator, Mapping, Sequence
from typing import Any
from uuid import UUID

import httpx

from notion_core import _checks

Content = str | Sequence[Mapping[str, Any]]
_HEADINGS = {"heading_1", "heading_2", "heading_3"}
_TEXT = _HEADINGS | {
    "paragraph",
    "quote",
    "bulleted_list_item",
    "numbered_list_item",
    "to_do",
}
_FLAGS = {"bold", "italic", "strikethrough", "underline", "code"}
_COLORS = {
    "gray",
    "brown",
    "orange",
    "yellow",
    "green",
    "blue",
    "purple",
    "pink",
    "red",
}
_COLORS |= {c + "_background" for c in _COLORS} | {"default"}
_MAX_COLOR_LENGTH = max(map(len, _COLORS))


def check_size(body: dict[str, Any]) -> None:
    # Use the same JSON encoder as notion-client's httpx.Client.build_request.
    if (
        len(httpx.Request("POST", "https://api.notion.com/", json=body).content)
        > 500_000
    ):
        raise ValueError


def _bounded_string(value: object, limit: int) -> str:
    # Check the underlying storage before even copying a subclass to plain str.
    if not isinstance(value, str) or str.__len__(value) > limit:
        raise ValueError
    return str.__str__(value)


def _string(value: object) -> str:
    value = _bounded_string(value, 2000)
    if len(value.encode("utf-16-le")) > 4000:
        raise ValueError
    return value


def _color(value: object) -> str:
    color = _bounded_string(value, _MAX_COLOR_LENGTH)
    if color not in _COLORS:
        raise ValueError
    return color


def _fields(value: object, allowed: set[str]) -> dict[str, Any]:
    # Read each field once. Reject unknown or repeated keys as we go, without
    # materializing an arbitrarily large mapping or retaining subclass keys.
    if not isinstance(value, Mapping):
        raise ValueError
    limit = max(map(len, allowed))
    fields: dict[str, Any] = {}
    for key in value:
        name = _bounded_string(key, limit)
        if name not in allowed or name in fields:
            raise ValueError
        fields[name] = value[key]
    return fields


def span(raw: Mapping[str, Any]) -> dict[str, Any]:
    fields = _fields(raw, {"type", "text", "annotations"})
    if _bounded_string(fields.get("type"), 4) != "text":
        raise ValueError
    data = _fields(fields.get("text"), {"content", "link"})
    text: dict[str, Any] = {"content": _string(data.get("content"))}
    if "link" in data:
        link = _fields(data["link"], {"url"})
        url = _string(link.get("url"))
        if not url.strip():
            raise ValueError
        text["link"] = {"url": url}
    result: dict[str, Any] = {"type": "text", "text": text}
    if "annotations" in fields:
        annotations = _fields(fields["annotations"], _FLAGS | {"color"})
        flags = _FLAGS.intersection(annotations)
        if any(type(annotations[k]) is not bool for k in flags):
            raise ValueError
        if "color" in annotations:
            annotations["color"] = _color(annotations["color"])
        result["annotations"] = annotations
    return result


def _array(values: Sequence[Any]) -> Iterator[Any]:
    if not isinstance(values, Sequence) or isinstance(
        values, (str, bytes, bytearray, memoryview)
    ):
        raise ValueError
    # Never ask for a length or hint. Reject the extra item before expanding it.
    for index, value in enumerate(values):
        if index == 100:
            raise ValueError
        yield value


def spans(values: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    try:
        return [span(value) for value in _array(values)]
    except Exception:
        # Raise outside the handler so iterator errors cannot leak caller data.
        failure = ValueError()
    raise failure


def filename(value: object) -> str:
    name = _bounded_string(value, 900)
    if (
        not name.isprintable()
        or not name.strip()
        or name in {".", ".."}
        or any(c in name for c in '/\\"')
        or len(name.encode()) > 900
    ):
        raise ValueError
    return name


def cover(value: object) -> dict[str, Any]:
    fields = _fields(value, {"type", "file_upload"})
    if _bounded_string(fields.get("type"), 11) != "file_upload":
        raise ValueError
    inner = _fields(fields.get("file_upload"), {"id"})
    uid = _bounded_string(inner.get("id"), 36)
    if not _checks.is_object_id(uid):
        raise ValueError
    return {"type": "file_upload", "file_upload": {"id": uid}}


def _content(kind: str, data: object, *, creating: bool) -> None:
    if creating and kind in ("file", "image") and isinstance(data, dict):
        placement = data.copy()
        if "caption" in placement:
            spans(placement.pop("caption"))
        cover(placement)
        return
    if kind not in _TEXT or not isinstance(data, dict) or not data:
        raise ValueError
    allowed = {"rich_text", "color"}
    if kind == "to_do":
        allowed.add("checked")
        if not isinstance(data.get("checked", False), bool):
            raise ValueError
    if creating and kind not in _HEADINGS:
        allowed.add("children")
    if set(data) - allowed:
        raise ValueError
    if "color" in data:
        _color(data["color"])
    if creating or "rich_text" in data:
        if not isinstance(data.get("rich_text"), list):
            raise ValueError
        spans(data["rich_text"])


def _snapshot(
    value: Mapping[str, Any] | Sequence[Any],
    *,
    native: bool = False,
    provisioning: bool = False,
) -> Any:
    # Repeated references can expand exponentially. Stop while encoding,
    # before materializing or decoding the full tree. Use compact JSON here;
    # check_size still measures the final wrapped request with httpx.
    encoder = json.JSONEncoder(
        allow_nan=False, ensure_ascii=False, separators=(",", ":")
    )
    encoded = bytearray()
    active: set[int] = set()

    def emit(chunk: bytes) -> None:
        if len(encoded) + len(chunk) > 500_000:
            raise ValueError
        encoded.extend(chunk)

    def quoted(text: str) -> None:
        # iterencode escapes a whole key or value before yielding a fragment.
        plain = _bounded_string(text, 500_000 - len(encoded) - 2)
        # Escape independent code-point slices, sharing one pair of quotes.
        emit(b'"')
        step = 4096
        for start in range(0, len(plain), step):
            escaped = encoder.encode(plain[start : start + step])
            emit(escaped[1:-1].encode())
        emit(b'"')

    def array(items: Sequence[Any], *, blocks: bool) -> None:
        emit(b"[")
        # Serialize each yield before advancing a possibly stateful iterator.
        # Raw page properties share the byte budget, not the native array limit.
        elements = _array(items) if native else items
        for index, child in enumerate(elements):
            if index:
                emit(b",")
            visit(child, block=blocks)
        emit(b"]")

    def visit(item: object, *, block: bool = False, key_name: str = "") -> None:
        if block:
            if not isinstance(item, Mapping):
                raise ValueError
        elif isinstance(item, str):
            quoted(item)
            return
        elif not isinstance(item, (dict, list, tuple)):
            emit(encoder.encode(item).encode())
            return
        if id(item) in active:
            raise ValueError
        active.add(id(item))
        if isinstance(item, dict) or (block and isinstance(item, Mapping)):
            emit(b"{")
            for index, (key, child) in enumerate(item.items()):
                if index:
                    emit(b",")
                if not isinstance(key, str):
                    if provisioning or (
                        key is not None and not isinstance(key, (int, float))
                    ):
                        raise ValueError
                    key = encoder.encode(key)
                quoted(key)
                emit(b":")
                visit(child, key_name=key)
            emit(b"}")
        elif isinstance(item, (list, tuple)):
            array(item, blocks=native and str.__eq__(key_name, "children"))
        active.remove(id(item))

    active.add(id(value))
    if isinstance(value, Mapping):
        emit(b"{")
        seen: set[str] = set()
        for key in value:
            name = _bounded_string(key, 500_000 - len(encoded) - 2)
            if not name.strip() or name in seen or (native and seen):
                raise ValueError
            if seen:
                emit(b",")
            seen.add(name)
            quoted(name)
            emit(b":")
            child = value[key]
            # Property values and block patches must be JSON objects.
            if not provisioning and not isinstance(child, dict):
                raise ValueError
            visit(child)
        emit(b"}")
    else:
        array(value, blocks=native)
    return json.loads(encoded, object_pairs_hook=_checks._unique_keys)


def update(raw: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError
    body: dict[str, Any] = _snapshot(raw, native=True)
    (kind,) = body
    _content(kind, body[kind], creating=False)
    check_size(body)
    return body


def _count(items: object, depth: int) -> int:
    if depth > 2 or not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise ValueError
    count = len(items)
    for item in items:
        if not isinstance(item, dict) or item.get("object", "block") != "block":
            raise ValueError
        kind = item.get("type")
        if not isinstance(kind, str) or set(item) - {"object", "type", kind}:
            raise ValueError
        data = item.get(kind)
        if kind == "divider" and data == {}:
            continue
        _content(kind, data, creating=True)
        if "children" in item[kind]:
            count += _count(item[kind]["children"], depth + 1)
    return count


def template(
    parent: dict[str, str], template_id: str, children: object, token: str
) -> dict[str, str]:
    if children is not None or "data_source_id" not in parent:
        raise ValueError
    uid = _checks.object_id(template_id, "template_id", token)
    if UUID(uid) == UUID(parent["data_source_id"]):
        raise ValueError
    return {"type": "template_id", "template_id": uid}


def children(values: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if isinstance(values, Mapping):
        raise ValueError
    items: list[dict[str, Any]] = _snapshot(values, native=True)
    if _count(items, 1) > 1000:
        raise ValueError
    return items
