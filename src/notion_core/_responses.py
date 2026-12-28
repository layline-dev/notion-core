"""Checks on what Notion sends back, made before anything is returned.

A list response is checked in full, and its cursor with it, before any of
its items is yielded. A caller that has seen an item can therefore rely on
the batch it came from being well formed.
"""

import re
from datetime import date, datetime
from typing import Any, TypeGuard
from urllib.parse import urlsplit
from uuid import UUID

from notion_core._checks import holds_token, is_object_id
from notion_core._errors import ReadError
from notion_core._write_payloads import _COLORS, _FLAGS

# Span styles as Notion reports them when none were requested.
_STYLES: dict[str, Any] = dict.fromkeys(sorted(_FLAGS), False) | {"color": "default"}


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


def expiry(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(
        r"[0-9]{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:[0-5]\d)", value
    ):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    raise malformed("Invalid expiry timestamp.")


def file_upload(response: object, token: str, target: str) -> dict[str, Any]:
    item = upload_identity(response, token, target)
    checked_upload_progress(item)
    return item


def upload_identity(response: object, token: str, target: str | None) -> dict[str, Any]:
    # A safe ID permits reconciliation even if the rest of the receipt is bad.
    if not is_object(response, "file_upload"):
        raise malformed("Expected a file upload.")
    uid = response.get("id")
    if (
        not is_object_id(uid)
        or holds_token(uid, token)
        or (target is not None and UUID(uid) != UUID(target))
    ):
        raise malformed("Invalid or mismatched file upload.")
    return response


def checked_upload_progress(item: dict[str, Any]) -> tuple[int, int] | None:
    check_request_status(item)
    check_terminal(item)
    length = item.get("content_length")
    if item.get("status") not in ("pending", "uploaded", "expired", "failed") or (
        length is not None and (type(length) is not int or length < 0)
    ):
        raise malformed("Invalid file upload metadata.")
    expiry(item.get("expiry_time"))
    if type(item.get("in_trash", False)) is not bool:
        raise malformed("Invalid upload trash state.")
    if "number_of_parts" not in item:
        return None
    parts = item["number_of_parts"]
    if isinstance(parts, dict):
        total, sent = parts.get("total"), parts.get("sent")
        if type(total) is int and type(sent) is int and 0 <= sent <= total:
            if item["status"] == "uploaded" and sent != total:
                raise malformed("Uploaded file has unsent parts.")
            return total, sent
    raise malformed("Invalid upload progress.")


def attachment(data: object, expected: str) -> None:
    # Hosted URLs are temporary; their presence cannot prove file identity.
    if not isinstance(data, dict) or "external" in data:
        raise ValueError
    if data.get("type") == "file_upload" and "file" not in data:
        upload = data.get("file_upload")
        if isinstance(upload, dict):
            uid = upload.get("id")
            if is_object_id(uid) and UUID(uid) == UUID(expected):
                return
    if data.get("type") == "file" and "file_upload" not in data:
        hosted = data.get("file")
        if isinstance(hosted, dict):
            expiry(hosted.get("expiry_time"))
            url = hosted.get("url")
            if not isinstance(url, str) or re.search(r"[\s\x00-\x1f\x7f-\x9f]", url):
                raise ValueError
            # urlsplit caches its input. Keep signed paths and queries out of it.
            origin = re.match(r"https://[^/?#]+", url)
            if origin and "@" not in origin[0] and not origin[0].endswith(":"):
                parsed = urlsplit(origin[0])
                # Accessing .port validates both syntax and range.
                if parsed.hostname and parsed.port != 0:
                    return
    raise ValueError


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
        _check_terminal_metadata(layer)
        if any(
            layer.get(key, False) is not False
            for key in ("incomplete", "is_incomplete")
        ):
            raise malformed("Notion's final batch indicates partial results.")


def _known_color(value: object) -> bool:
    return isinstance(value, str) and value in _COLORS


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
        or any(type(styles.get(flag, False)) is not bool for flag in _FLAGS)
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
    expected = _STYLES | wanted.get("annotations", {})
    return (
        content == wanted["text"]["content"]
        and url == wanted["text"].get("link", {}).get("url")
        and all(
            styles.get(key, value) == expected[key] for key, value in _STYLES.items()
        )
    )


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
    cursor = _next_cursor(response, has_more, seen, token)
    if not has_more:
        _check_terminal_metadata(response)
        descriptor = response.get("property_item")
        if item_type == "property_item" and isinstance(descriptor, dict):
            check_request_status(descriptor)
            _check_terminal_metadata(descriptor)
    # Each item describes only itself, so it must be complete on every page;
    # the list and its property descriptor may advertise more until the last.
    # On the last page the list is checked first, as it always was.
    for item in items:
        check_request_status(item)
        _check_terminal_metadata(item)
    return items, cursor


def _check_terminal_metadata(value: dict[str, Any]) -> None:
    # Only the immediate metadata describes this batch, not nested property values.
    check_terminal(value)
    if any(value.get(key, False) is not False for key in ("partial", "is_partial")):
        raise malformed("Notion's answer indicates partial results.")


def _next_cursor(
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


def _identity(value: object, token: str, expected: str | None = None) -> UUID:
    if not is_object_id(value) or holds_token(value, token):
        raise malformed("Invalid resource ID.")
    uid = UUID(value)
    if expected is not None and uid != UUID(expected):
        raise malformed("Resource ID does not match the request.")
    return uid


def _parent(item: dict[str, Any], key: str, token: str, expected: str | None) -> UUID:
    parent = item.get("parent")
    if (
        not isinstance(parent, dict)
        or set(parent) != {"type", key}
        or parent["type"] != key
    ):
        raise malformed("Missing or ambiguous resource parent.")
    uid = _identity(parent[key], token, expected)
    if key in item:
        _identity(item[key], token, parent[key])
    return uid


def database_created(response: object, token: str, page_id: str) -> dict[str, Any]:
    item = single(response, "database")
    check_terminal(item)
    database = _identity(item.get("id"), token)
    page = _parent(item, "page_id", token, page_id)
    sources = item.get("data_sources")
    if not isinstance(sources, list) or len(sources) != 1:
        raise malformed("Expected exactly one initial source.")
    (source,) = sources
    if not isinstance(source, dict) or not isinstance(source.get("name"), str):
        raise malformed("Invalid initial source.")
    if "database_id" in item:
        _identity(item["database_id"], token, item["id"])
    if source.get("object", "data_source") != "data_source":
        raise malformed("Unexpected initial source type.")
    uid = _identity(source.get("id"), token)
    if "data_source_id" in source:
        _identity(source["data_source_id"], token, source["id"])
    if len({uid, database, page}) != 3:
        raise malformed("Conflicting resource identities.")
    if "parent" in source:
        _parent(source, "database_id", token, item["id"])
    if "database_id" in source:
        _identity(source["database_id"], token, item["id"])
    if "data_source_id" in item:
        _identity(item["data_source_id"], token, source["id"])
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
        _check_terminal_metadata(item)
    else:
        check_terminal(item)
    uid = _identity(item.get("id"), token, target)
    if "view_id" in item:
        _identity(item["view_id"], token, item["id"])
    if reference and "parent" not in item:
        database = _identity(database_id, token)
        if "database_id" in item:
            _identity(item["database_id"], token, database_id)
    else:
        database = _parent(item, "database_id", token, database_id)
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
        source = _identity(item.get("data_source_id"), token, data_source_id)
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
        _identity(response[scope], token, database_id or data_source_id)
    cursor = _next_cursor(response, response["has_more"], seen, token)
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
                or _identity(item.get("id"), token) == _identity(data_source_id, token)
            ):
                raise malformed("Invalid template reference.")
            if "data_source_id" in item:
                _identity(item["data_source_id"], token, data_source_id)
    return response, items, cursor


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
