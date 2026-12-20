"""Validate the small native content subset before pacing or dispatch."""

import json
from collections.abc import Mapping, Sequence
from typing import Any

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


def span(raw: Mapping[str, Any]) -> dict[str, Any]:
    if (
        not isinstance(raw, Mapping)
        or raw.get("type") != "text"
        or set(raw) - {"type", "text", "annotations"}
    ):
        raise ValueError
    data = raw.get("text")
    if not isinstance(data, Mapping) or set(data) - {"content", "link"}:
        raise ValueError
    text: dict[str, Any] = {"content": _string(data.get("content"))}
    if "link" in data:
        link = data["link"]
        if not isinstance(link, Mapping) or set(link) != {"url"}:
            raise ValueError
        url = _string(link["url"])
        if not url.strip():
            raise ValueError
        text["link"] = {"url": url}
    result: dict[str, Any] = {"type": "text", "text": text}
    if "annotations" in raw:
        style = raw["annotations"]
        if not isinstance(style, Mapping) or set(style) - _FLAGS - {"color"}:
            raise ValueError
        if any(not isinstance(style[k], bool) for k in _FLAGS.intersection(style)):
            raise ValueError
        annotations = dict(style)
        if "color" in annotations:
            annotations["color"] = _color(annotations["color"])
        result["annotations"] = annotations
    return result


def spans(values: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if (
        not isinstance(values, Sequence)
        or isinstance(values, (str, bytes, bytearray))
        or len(values) > 100
    ):
        raise ValueError
    return [span(value) for value in values]


def _content(kind: str, data: object, *, creating: bool) -> None:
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


def _snapshot(value: object) -> Any:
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

    def visit(item: object) -> None:
        if isinstance(item, str):
            quoted(item)
            return
        if not isinstance(item, (dict, list, tuple)):
            emit(encoder.encode(item).encode())
            return
        if id(item) in active:
            raise ValueError
        active.add(id(item))
        if isinstance(item, dict):
            emit(b"{")
            for index, (key, child) in enumerate(item.items()):
                if index:
                    emit(b",")
                if not isinstance(key, str):
                    if key is not None and not isinstance(key, (int, float)):
                        raise ValueError
                    key = encoder.encode(key)
                quoted(key)
                emit(b":")
                visit(child)
            emit(b"}")
        else:
            emit(b"[")
            for index, child in enumerate(item):
                if index:
                    emit(b",")
                visit(child)
            emit(b"]")
        active.remove(id(item))

    visit(value)
    snapshot = json.loads(encoded, object_pairs_hook=_checks._unique_keys)
    # Root property names and update kinds must be nonblank as plain strings.
    if isinstance(snapshot, dict) and any(not key.strip() for key in snapshot):
        raise ValueError
    return snapshot


def update(raw: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError
    body: dict[str, Any] = _snapshot(dict(raw))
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


def children(values: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(values, Sequence) or not 1 <= len(values) <= 100:
        raise ValueError
    items: list[dict[str, Any]] = _snapshot(list(values))
    if _count(items, 1) > 1000:
        raise ValueError
    return items
