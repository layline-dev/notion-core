"""Checks on block write receipts, including positioned appends."""

import re
from datetime import date, datetime
from typing import Any
from uuid import UUID

from notion_core._checks import holds_token, is_object_id
from notion_core._responses import (
    check_terminal,
    check_terminal_metadata,
    malformed,
    single,
)
from notion_core._styles import COLORS, FLAGS, REPORTED_DEFAULTS
from notion_core._upload_receipts import attachment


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
    if not isinstance(items, list) or envelope.get("type", "block") != "block":
        raise malformed("Incomplete block receipt.")
    if len(items) != len(children):
        if after is not None and len(items) > 1 and _simple_paragraph(children):
            return _positioned(envelope, items, token, parent_id, children[0], after)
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
        if uid in seen:
            raise malformed("Invalid appended block identity.")
        seen.add(uid)
        parent_kind = _sibling_parent(item, parent_id, parent_kind)
    return envelope


def _sibling_parent(item: dict[str, Any], parent_id: str, kind: str | None) -> str:
    parent = item.get("parent")
    if not isinstance(parent, dict):
        raise malformed("Invalid appended block identity.")
    key = parent.get("type")
    if (
        key not in ("page_id", "block_id")
        or set(parent) != {"type", key}
        or not is_object_id(parent[key])
        or UUID(parent[key]) != UUID(parent_id)
        or (kind is not None and key != kind)
    ):
        raise malformed("Invalid appended block parent.")
    return str(key)


def _simple_paragraph(children: list[dict[str, Any]]) -> bool:
    # One paragraph with one text span, no nested children: the only shape
    # whose content can identify it among neighbors in a positioned receipt.
    if len(children) != 1 or children[0]["type"] != "paragraph":
        return False
    data = children[0]["paragraph"]
    spans = data.get("rich_text")
    return (
        set(data) <= {"rich_text", "color"}
        and isinstance(spans, list)
        and len(spans) == 1
        and isinstance(spans[0], dict)
        and spans[0].get("type") == "text"
    )


def _positioned(
    envelope: dict[str, Any],
    items: list[Any],
    token: str,
    parent_id: str,
    child: dict[str, Any],
    after: str,
) -> dict[str, Any]:
    """Pick the one requested paragraph out of a receipt that lists neighbors.

    Neither the receipt nor any result, nor the `request_status` of either,
    may be marked partial or unfinished. Every result must be a well-formed
    sibling under the requested parent with a unique ID. Every paragraph
    among them, whether or not it matches, must hold structurally valid rich
    text and no inline children. Exactly one result other than the anchor
    must carry the requested text, link, styles and color. When the anchor
    is listed, the match must follow it directly. Only the match is
    returned. Matching content is not proof that the block is new.
    """
    _settled(envelope)
    parent, anchor = UUID(parent_id), UUID(after)
    seen: set[UUID] = set()
    parent_kind = None
    anchor_at = None
    matches = []
    for index, item in enumerate(items):
        block(item, token)
        _settled(item)
        uid = UUID(item["id"])
        if uid in seen or uid == parent:
            raise malformed("Invalid appended block identity.")
        seen.add(uid)
        parent_kind = _sibling_parent(item, parent_id, parent_kind)
        same = item["type"] == "paragraph" and _same_paragraph(
            item["paragraph"], child["paragraph"]
        )
        if uid == anchor:
            anchor_at = index
        elif same:
            matches.append(index)
    if len(matches) != 1:
        raise malformed("Ambiguous block receipt.")
    (index,) = matches
    found = items[index]
    if any(
        found.get(flag) is True for flag in ("has_children", "archived", "in_trash")
    ) or (anchor_at is not None and index != anchor_at + 1):
        raise malformed("Appended block contradicts the request.")
    return {**envelope, "results": [found]}


def _settled(value: dict[str, Any]) -> None:
    # The receipt or block, then its own request_status, one level deep.
    status = value.get("request_status")
    for layer in (value, status) if isinstance(status, dict) else (value,):
        check_terminal_metadata(layer)
        if any(
            layer.get(key, False) is not False
            for key in ("incomplete", "is_incomplete")
        ):
            raise malformed("Notion's final batch indicates partial results.")


def _known_color(value: object) -> bool:
    return isinstance(value, str) and value in COLORS


def _same_paragraph(data: dict[str, Any], wanted: dict[str, Any]) -> bool:
    spans = data.get("rich_text")
    if (
        not isinstance(spans, list)
        or not isinstance(data.get("children", []), list)
        or not _known_color(data.get("color", "default"))
    ):
        raise malformed("Invalid rich text.")
    if data.get("children"):
        # Inline children, of any shape, are never part of a simple paragraph.
        raise malformed("Unexpected inline children.")
    # Check every span's shape, not only the first, before deciding.
    same = [_same_span(span, wanted["rich_text"][0]) for span in spans]
    return same == [True] and data.get("color", "default") == wanted.get(
        "color", "default"
    )


# Span keys that hold shared fields, never a type-specific payload.
_SPAN_FIELDS = frozenset({"type", "annotations", "plain_text", "href"})


# Mention subtypes identified by an object ID.
_MENTION_IDS = frozenset({"page", "user", "database", "data_source"})


_TEMPLATES = frozenset({"template_mention_date", "template_mention_user"})


_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


_MOMENT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?"
    # An offset's hours run 00 to 23 and its minutes 00 to 59: Python accepts
    # +05:99 as 6:39, which is not an offset anyone wrote.
    r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?"
)


def _date_kind(value: object) -> type[date] | None:
    """`date` or `datetime` for a valid ISO date or timestamp, else None."""
    if isinstance(value, str):
        kind = date if _DAY.fullmatch(value) else None
        if _MOMENT.fullmatch(value):
            kind = datetime
        if kind is not None:
            try:
                kind.fromisoformat(value)
            except ValueError:
                return None
            return kind
    return None


def _known_mention(data: dict[str, Any]) -> bool:
    """The minimum structure of a mention: identity for the known subtypes.

    Unknown subtypes need only an object payload. This is a structural check
    of neighboring content, not validation of everything Notion may report.
    """
    sub = data.get("type")
    if not isinstance(sub, str) or not sub or sub == "type":
        return False
    value = data.get(sub)
    if not isinstance(value, dict):
        return False
    if sub in _MENTION_IDS:
        return is_object_id(value.get("id")) and value.get("object", sub) == sub
    if sub == "date":
        start, end = _date_kind(value.get("start")), value.get("end")
        return (
            start is not None
            and (end is None or _date_kind(end) is start)
            and isinstance(value.get("time_zone"), str | None)
        )
    if sub in ("link_preview", "link_mention"):
        link = value.get("url" if sub == "link_preview" else "href")
        return isinstance(link, str) and bool(link.strip())
    if sub == "template_mention":
        template = value.get("type")
        # Membership hashes its operand: test the type first, so a list or
        # dict subtype is malformed rather than a TypeError.
        return (
            isinstance(template, str)
            and template in _TEMPLATES
            and isinstance(value.get(template), str)
        )
    return True


def _same_span(span: object, wanted: dict[str, Any]) -> bool:
    if not isinstance(span, dict):
        raise malformed("Invalid rich text.")
    kind, styles = span.get("type"), span.get("annotations", {})
    if (
        not isinstance(kind, str)
        or not kind
        or kind in _SPAN_FIELDS
        or not isinstance(span.get(kind), dict)
        or not isinstance(styles, dict)
        # Notion may omit a default style. A present one must be valid.
        or any(type(styles.get(flag, False)) is not bool for flag in FLAGS)
        or not _known_color(styles.get("color", "default"))
        or not isinstance(span.get("plain_text", ""), str)
        or not isinstance(span.get("href"), str | None)
    ):
        raise malformed("Invalid rich text.")
    data = span[kind]
    if kind == "mention":
        if not _known_mention(data):
            raise malformed("Invalid rich text.")
    elif kind == "equation" and not isinstance(data.get("expression"), str):
        raise malformed("Invalid rich text.")
    if kind != "text":
        return False
    content, link = data.get("content"), data.get("link")
    if not isinstance(content, str) or not (
        link is None
        or (
            isinstance(link, dict)
            and set(link) == {"url"}
            and isinstance(link["url"], str)
        )
    ):
        raise malformed("Invalid rich text.")
    url = None if link is None else link["url"]
    # Derived fields cannot identify a block, but must never contradict it.
    if span.get("plain_text", content) != content or span.get("href", url) != url:
        raise malformed("Contradictory rich text.")
    expected = REPORTED_DEFAULTS | wanted.get("annotations", {})
    return (
        content == wanted["text"]["content"]
        and url == wanted["text"].get("link", {}).get("url")
        and all(
            styles.get(key, value) == expected[key]
            for key, value in REPORTED_DEFAULTS.items()
        )
    )
