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


def check_size(body: dict[str, Any]) -> None:
    # Use the same JSON encoder as notion-client's httpx.Client.build_request.
    if (
        len(httpx.Request("POST", "https://api.notion.com/", json=body).content)
        > 500_000
    ):
        raise ValueError


def _string(value: object) -> str:
    if not isinstance(value, str) or len(value.encode("utf-16-le")) > 4000:
        raise ValueError
    return value


def _color(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError
    color = str.__str__(value)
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
    for fragment in encoder.iterencode(value):
        chunk = fragment.encode()
        if len(encoded) + len(chunk) > 500_000:
            raise ValueError
        encoded.extend(chunk)
    return json.loads(encoded, object_pairs_hook=_checks._unique_keys)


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
