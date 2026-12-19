"""Document reads through the real SDK and the socket-denied fake transport."""

import pytest

from notion_core import ReadError, values
from tests.fake_notion import PAGE_ID, PROVIDER_TEXT, TOKEN, block, error, listing, ok

PAGE = f"/v1/pages/{PAGE_ID}"
BODY = f"/v1/blocks/{PAGE_ID}/children"
ROOT = {
    "object": "page",
    "id": PAGE_ID,
    "last_edited_time": "2026-01-01T00:00:00Z",
    "properties": {},
}


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_empty_snapshot(notion, make_reader, version):
    notion.add("GET", PAGE, ok(ROOT), ok(ROOT))
    notion.add("GET", BODY, ok(listing([])))
    with make_reader(notion_version=version) as reader:
        doc = reader.get_document(PAGE_ID, max_requests=3)
    assert doc.page_id == PAGE_ID and doc.raw_page == ROOT
    assert doc.is_complete and doc.issues == doc.blocks == ()
    assert doc.properties == {} and doc.plain_text() == ""
    assert [
        (r.method, r.url.path, r.headers["Notion-Version"]) for r in notion.requests
    ] == [("GET", path, version) for path in (PAGE, BODY, PAGE)]


TEXT_BLOCKS = (
    "paragraph",
    "heading_1",
    "heading_2",
    "heading_3",
    "bulleted_list_item",
    "numbered_list_item",
    "to_do",
    "toggle",
    "callout",
    "quote",
    "template",
    "code",
)


def node(number, kind="paragraph", more=False, parent=PAGE_ID, **payload):
    if kind in TEXT_BLOCKS:
        payload.setdefault("rich_text", [])
    key = "page_id" if parent == PAGE_ID else "block_id"
    return block(number) | {
        "type": kind,
        kind: payload,
        "has_children": more,
        "parent": {"type": key, key: parent},
    }


def children(raw):
    return f"/v1/blocks/{raw['id']}/children"


def queue(notion, *responses, properties=None, final=None):
    root = ROOT | {"properties": properties or {}}
    notion.add("GET", PAGE, ok(root), ok(final if final is not None else root))
    if responses:
        notion.add("GET", BODY, *map(ok, responses))


def fails(reader, kind="malformed", **options):
    with pytest.raises(ReadError) as caught:
        reader.get_document(PAGE_ID, **options)
    exc = caught.value
    assert exc.kind == kind and exc.__context__ is exc.__cause__ is None
    assert all(s not in repr(exc) for s in (TOKEN, PROVIDER_TEXT, PAGE_ID))


@pytest.mark.parametrize(
    "option",
    [
        {"allow_partial": 1},
        {"max_depth": False},
        {"max_blocks": 0},
        {"max_requests": 2},
        {"max_requests": True},
        {"max_blocks": 1.5},
        {"max_depth": -1},
        {"max_depth": None},
    ],
)
def test_before_io(notion, make_reader, option):
    fails(make_reader(), "invalid", **option)
    assert not notion.requests


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_sibling_order_and_local_cursors(notion, make_reader, version):
    a = node(1, "column_list", True)
    b = node(2, "synced_block", True, synced_from=None)
    c = node(3, "column", True, a["id"])
    d = node(4, "heading_2", True, c["id"])
    e = node(5, "bulleted_list_item", True, d["id"])
    f = node(6, parent=e["id"])
    g = node(7, parent=b["id"])
    queue(
        notion,
        listing([a], next_cursor="same"),
        listing([], next_cursor="two"),
        listing([b]),
    )
    notion.add(
        "GET", children(a), ok(listing([], next_cursor="same")), ok(listing([c]))
    )
    for parent, child in ((c, d), (d, e), (e, f), (b, g)):
        notion.add("GET", children(parent), ok(listing([child])))
    with make_reader(notion_version=version) as reader:
        doc = reader.get_document(PAGE_ID, max_requests=11, max_blocks=7, max_depth=5)
    assert [n.raw for n in doc.walk()] == [a, c, d, e, f, b, g]
    paths = [PAGE, BODY, BODY, BODY, *map(children, [a, a, c, d, e, b]), PAGE]
    assert [
        (r.method, r.url.path, r.headers["Notion-Version"]) for r in notion.requests
    ] == [("GET", p, version) for p in paths]
    assert [r.url.params.get("start_cursor") for r in notion.requests] == [
        None,
        None,
        "same",
        "two",
        None,
        "same",
        None,
        None,
        None,
        None,
        None,
    ]


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize(
    "change,kind",
    [
        ({"id": block()["id"]}, "malformed"),
        ({"object": "user"}, "malformed"),
        ({"properties": []}, "malformed"),
        ({"last_edited_time": None}, "malformed"),
        ({"last_edited_time": "badT"}, "malformed"),
        ({"archived": 1}, "malformed"),
        ({"last_edited_time": "2026-01-02T00:00:00Z"}, "incomplete"),
        ({"in_trash": True}, "incomplete"),
    ],
)
def test_final_anchor(notion, make_reader, partial, change, kind):
    queue(notion, listing([]), final=ROOT | change)
    fails(make_reader(), kind, allow_partial=partial)


@pytest.mark.parametrize(
    "change",
    [
        {"parent": {}},
        {"parent": {"type": "block_id", "block_id": PAGE_ID}},
        {"parent": {"type": "page_id", "page_id": block()["id"]}},
        {"id": PAGE_ID.upper().replace("-", "")},
        {"id": "bad"},
        {"type": []},
        {"paragraph": []},
        {"has_children": 1},
        {"object": "page"},
        {"paragraph": {"rich_text": [{}]}},
        {"type": "synced_block", "synced_block": {}},
    ],
)
def test_validate_entire_batch_even_beyond_cap(notion, make_reader, change):
    queue(notion, listing([node(1), node(2) | change]))
    fails(make_reader(), allow_partial=True, max_blocks=1)


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize(
    "batch,kind",
    [
        (listing([], has_more=True), "malformed"),
        (listing([], next_cursor=TOKEN), "malformed"),
        (listing([], next_cursor="x", has_more=False), "malformed"),
        (listing([], next_cursor="same"), "malformed"),
        (listing([node(1) | {"id": block(1)["id"].replace("-", "")}]), "malformed"),
        (listing([], request_status={"type": "incomplete"}), "incomplete"),
    ],
)
def test_bad_second_batch(notion, make_reader, partial, batch, kind):
    queue(notion, listing([node(1)], next_cursor="same"), batch)
    fails(make_reader(), kind, allow_partial=partial)


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("limit", ["max_depth", "max_requests", "max_blocks"])
def test_limits(notion, make_reader, partial, limit):
    a = node(1, "toggle", True)
    queue(notion, listing([a, node(2, "quote", True)]))
    options = {limit: 3 if limit == "max_requests" else 1}
    if not partial:
        fails(make_reader(), "incomplete", **options)
        return
    doc = make_reader().get_document(PAGE_ID, allow_partial=True, **options)
    assert not doc.is_complete and doc.issues[0].reason == limit
    assert doc.issues[0].affected_id == (PAGE_ID if limit == "max_blocks" else a["id"])
    assert doc.issues[-1].reason == (limit if limit == "max_depth" else "remainder")
    assert [r.url.path for r in notion.requests] == [PAGE, BODY, PAGE]


def test_empty_pages_are_charged(notion, make_reader):
    queue(notion, *(listing([], next_cursor=str(i)) for i in range(10)))
    doc = make_reader().get_document(PAGE_ID, max_requests=6, allow_partial=True)
    assert [i.reason for i in doc.issues] == ["max_requests", "remainder"]
    assert len(notion.requests) == 6 and notion.requests[-1].url.path == PAGE


@pytest.mark.parametrize(
    "status,kind",
    [
        (403, "denied"),
        (404, "missing"),
        (401, "denied"),
        (503, "transient"),
        (429, "limited"),
    ],
)
@pytest.mark.parametrize("partial", [True, False])
def test_nested_failure(notion, make_reader, status, kind, partial, caplog):
    a, b = node(1, "toggle", True), node(2, "toggle", True)
    queue(notion, listing([a, b]))
    count = 2 if status in (503, 429) else 1
    notion.add("GET", children(a), *(error(status) for _ in range(count)))
    reader = make_reader(max_attempts=2)
    if partial and status in (403, 404):
        notion.add("GET", children(b), ok(listing([node(3, parent=b["id"])])))
        doc = reader.get_document(PAGE_ID, allow_partial=True)
        assert doc.blocks[1].children and doc.issues[0].path == (0,)
        assert doc.issues[0].reason == kind and doc.issues[0].affected_id == a["id"]
    else:
        fails(reader, kind, allow_partial=partial)
        assert len(notion.requests) == 2 + count
    assert TOKEN not in caplog.text and PROVIDER_TEXT not in caplog.text


@pytest.mark.parametrize("path", [PAGE, BODY])
def test_denial_at_root(notion, make_reader, path):
    if path == BODY:
        queue(notion)
    notion.add("GET", path, error(403))
    fails(make_reader(), "denied", allow_partial=True)


PID = "%3AUPa"
PROP = f"{PAGE}/properties/{PID}"
SPAN = {"plain_text": "repeat"}


def prop(kind="rich_text", count=1, **extra):
    value = SPAN if kind in ("title", "rich_text") else {"id": PAGE_ID}
    return {"id": PID, "type": kind, kind: [value] * count, "extra": [1], **extra}


def items(kind="rich_text", count=1, cursor=None):
    info = {
        "id": PID,
        "type": kind,
        kind: {},
        "next_url": "https://ignore.invalid" if cursor else None,
    }
    item = {
        "object": "property_item",
        "id": PID,
        "type": kind,
        kind: prop(kind)[kind][0],
    }
    return listing(
        [item] * count, type="property_item", property_item=info, next_cursor=cursor
    )


@pytest.mark.parametrize("kind", ["title", "rich_text", "people", "relation"])
@pytest.mark.parametrize(
    "count,flag",
    [(24, {}), (25, {}), (25, {"has_more": False}), (26, {}), (1, {"has_more": True})],
)
def test_property_completion(notion, make_reader, kind, count, flag):
    preview = prop(kind, count, **flag)
    fields = {"Name": preview}
    queue(notion, listing([]), properties=fields)
    paths = [PAGE, BODY, PAGE]
    if count != 24:
        notion.add("GET", PROP, ok(items(kind, 24, "next")), ok(items(kind, 2)))
        paths[1:1] = [PROP, PROP]
    doc = make_reader().get_document(PAGE_ID, max_requests=len(paths))
    assert [r.url.raw_path.split(b"?")[0].decode() for r in notion.requests] == paths
    assert doc.raw_page["properties"] == fields
    expected = preview if count == 24 else prop(kind, 26, has_more=False)
    assert doc.properties == {"Name": expected}
    doc.properties["Name"][kind][0].clear()
    assert doc.properties["Name"] == expected
    decoded = values.decode(doc.properties)["Name"]
    assert len(decoded) == len(expected[kind]) * (
        6 if kind in ("title", "rich_text") else 1
    )
    if count == 25 and not flag:
        with pytest.raises(ValueError):
            values.decode(fields)


@pytest.mark.parametrize(
    "change",
    [
        {"type": "block"},
        {"property_item": {}},
        {"property_item": {"id": "other", "type": "rich_text"}},
        {"property_item": {"id": PID, "type": "people"}},
        {"next_cursor": "extra"},
        {"results": [items()["results"][0] | {"id": "wrong"}]},
        {"results": [items()["results"][0] | {"type": "people"}]},
        {"results": [items()["results"][0] | {"rich_text": {}}]},
    ],
)
def test_bad_late_property(notion, make_reader, change):
    queue(notion, properties={"Name": prop(has_more=True)})
    notion.add("GET", PROP, ok(items(cursor="a")), ok(items() | change))
    fails(make_reader(), allow_partial=True)


@pytest.mark.parametrize(
    "mode", ["denied", "missing", "interrupted", "empty", "before_body", "auth"]
)
def test_property_not_confused_with_clear(notion, make_reader, mode):
    fields = {
        "Name": prop(has_more=True),
        "Other": {"id": "a", "type": "number", "number": 0},
    }
    queue(notion, listing([]), properties=fields)
    if mode in ("empty", "before_body"):
        notion.add("GET", PROP, ok(items(count=0)))
    else:
        notion.add(
            "GET",
            PROP,
            ok(items(cursor="a")),
            error({"auth": 401, "missing": 404}.get(mode, 403)),
        )
    if mode == "auth":
        fails(make_reader(), "denied", allow_partial=True)
        return
    stop = mode in ("interrupted", "before_body")
    doc = make_reader().get_document(
        PAGE_ID, allow_partial=True, max_requests=3 if stop else 5
    )
    assert doc.raw_page["properties"] == fields
    assert doc.is_complete == (mode == "empty")
    if mode in ("empty", "before_body"):
        assert doc.properties["Name"]["rich_text"] == []
    else:
        assert "Name" not in doc.properties and doc.issues[0].affected_id == PID
        assert doc.issues[0].path == ("properties", 0)
    if stop:
        assert len(notion.requests) == 3 and doc.issues[-1].reason == "remainder"
    else:
        assert doc.properties["Other"] == fields["Other"]


@pytest.mark.parametrize("partial", [True, False])
def test_unavailable_calculations(notion, make_reader, partial):
    formula = {
        "id": "f",
        "type": "formula",
        "formula": {"type": "number", "number": None},
    }
    rollup = {
        "id": "r",
        "type": "rollup",
        "rollup": {"type": "array", "array": [prop()]},
    }
    fields = {
        "F": formula,
        "R": rollup,
        "Incomplete": rollup | {"id": "i", "rollup": {"type": "incomplete"}},
        "Truncated": formula | {"id": "t", "has_more": True},
    }
    queue(notion, listing([]), properties=fields)
    if not partial:
        fails(make_reader(), "incomplete")
        return
    doc = make_reader().get_document(PAGE_ID, allow_partial=True)
    assert doc.properties == {"F": formula, "R": rollup}
    assert [i.reason for i in doc.issues] == ["unavailable_property"] * 2
    assert [i.affected_id for i in doc.issues] == ["i", "t"]
    assert doc.plain_text() == ""  # property gaps are not body text


def test_deep_tree_without_python_recursion(notion, make_reader):
    depth = 1100
    parent = PAGE_ID
    queue(notion)
    for number in range(1, depth + 1):
        raw = node(number, "toggle", number < depth, parent)
        notion.add("GET", f"/v1/blocks/{parent}/children", ok(listing([raw])))
        parent = raw["id"]
    doc = make_reader().get_document(
        PAGE_ID, max_depth=depth, max_blocks=depth, max_requests=depth + 2
    )
    assert doc.is_complete and len(list(doc.walk())) == depth
    assert doc.plain_text() == "\n" * (depth - 1)
    assert doc.by_id(parent).children == ()
    assert len(notion.requests) == depth + 2


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_multiple_property_order_and_cursors(notion, make_reader, version):
    other = f"{PAGE}/properties/abc"
    fields = {"Z": prop(has_more=True), "A": prop(has_more=True) | {"id": "abc"}}
    queue(notion, listing([]), properties=fields)
    for path, key in ((PROP, PID), (other, "abc")):
        for cursor in ("same", None):
            batch = items(cursor=cursor)
            batch["property_item"]["id"] = key
            batch["results"][0].update(id=key, rich_text={"plain_text": cursor or "!"})
            notion.add("GET", path, ok(batch))
    doc = make_reader(notion_version=version).get_document(PAGE_ID, max_requests=7)
    assert values.decode(doc.properties) == {"Z": "same!", "A": "same!"}
    assert list(doc.properties) == ["Z", "A"]
    paths = [PAGE, PROP, PROP, other, other, BODY, PAGE]
    assert [
        (r.method, r.url.raw_path.split(b"?")[0].decode(), r.headers["Notion-Version"])
        for r in notion.requests
    ] == [("GET", p, version) for p in paths]
    assert [r.url.params.get("start_cursor") for r in notion.requests] == [
        None,
        None,
        "same",
        None,
        "same",
        None,
        None,
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"has_more": True},
        {"next_cursor": "extra"},
        {"next_url": "https://x.invalid"},
        {"rich_text": []},
        {"incomplete_reason": "limit"},
    ],
)
def test_bad_property_metadata(notion, make_reader, change):
    queue(notion, listing([]), properties={"X": prop(has_more=True)})
    batch = items()
    batch["property_item"].update(change)
    notion.add("GET", PROP, ok(batch))
    fails(make_reader(), allow_partial=True)


def test_nested_late_denial_preserves_checked_siblings(notion, make_reader):
    parent = node(1, "toggle", True)
    first = node(2, parent=parent["id"])
    queue(notion, listing([parent]))
    notion.add(
        "GET", children(parent), ok(listing([first], next_cursor="x")), error(404)
    )
    doc = make_reader().get_document(PAGE_ID, allow_partial=True)
    assert doc.blocks[0].children[0].raw == first
    assert doc.issues[0].affected_id == parent["id"] and doc.issues[0].path == (0,)
    assert "[gap: missing]" in doc.plain_text()


@pytest.mark.parametrize(
    "change",
    [
        {"id": TOKEN},
        {"id": ".."},
        {"next_cursor": "x"},
        {"has_more": 1},
        {"rich_text": None},
    ],
)
def test_unsafe_property(notion, make_reader, change):
    queue(notion, properties={"X": prop() | change})
    fails(make_reader(), allow_partial=True)
    assert len(notion.requests) == 1


def test_invalid_equation(notion, make_reader):
    queue(notion, listing([node(1, "equation", expression=1)]))
    fails(make_reader(), allow_partial=True)


def test_block_cap_before_next_list(notion, make_reader):
    queue(notion, listing([node(1)], next_cursor="still-more"))
    doc = make_reader().get_document(PAGE_ID, max_blocks=1, allow_partial=True)
    assert [(i.reason, i.path) for i in doc.issues] == [
        ("max_blocks", ()),
        ("remainder", ()),
    ]
    assert doc.plain_text() == "\n[gap: max_blocks]\n[gap: remainder]"
    assert len(notion.requests) == 3


@pytest.mark.parametrize("partial", [True, False])
@pytest.mark.parametrize(
    "status,code,kind",
    [
        (403, "public_api_request_blocked", "blocked"),
        (403, None, "denied"),
        (404, None, "missing"),
    ],
)
def test_late_property_errors(notion, make_reader, partial, status, code, kind):
    queue(notion, listing([]), properties={"X": prop(has_more=True)})
    notion.add("GET", PROP, ok(items(cursor="x")), error(status, code))
    if partial and not code:
        doc = make_reader().get_document(PAGE_ID, allow_partial=True)
        assert doc.issues[0].reason == kind and not doc.properties
    else:
        fails(make_reader(), kind, allow_partial=partial)


def test_retries_inside_budget_and_no_shared_state(notion, make_reader):
    reader = make_reader(max_attempts=2)
    for _ in range(2):
        queue(notion)
        notion.add("GET", BODY, error(503), ok(listing([])))
        assert reader.get_document(PAGE_ID, max_requests=3).is_complete
    assert len(notion.requests) == 8


@pytest.mark.parametrize("paged", [False, True])
@pytest.mark.parametrize("mixed", [False, True])
def test_raw_groups(notion, make_reader, paged, mixed):
    people = [{"object": "group", "id": PAGE_ID}]
    if mixed:
        people.append({"object": "user", "id": block()["id"], "name": "Example"})
    preview = prop("people", has_more=paged) | {"people": [] if paged else people}
    queue(notion, listing([]), properties={"Team": preview})
    if paged:
        batch = items("people")
        batch["results"] = [batch["results"][0] | {"people": p} for p in people]
        notion.add("GET", PROP, ok(batch))
    doc = make_reader().get_document(PAGE_ID)
    assert doc.is_complete and doc.raw_page["properties"]["Team"] == preview
    assert doc.properties["Team"] == preview | {"people": people, "has_more": False}
    with pytest.raises(ValueError):
        values.decode(doc.properties)


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("kind", TEXT_BLOCKS)
def test_missing_text(notion, make_reader, partial, kind):
    queue(notion, listing([node(1, kind) | {kind: {}}]))
    fails(make_reader(), allow_partial=partial)


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("where", ["block", "children", "property"])
@pytest.mark.parametrize(
    "flags",
    [
        {"incomplete_reason": PROVIDER_TEXT},
        {"next_url": "https://ignore.invalid"},
        {"has_more": True},
        {"has_more": 0},
        {"next_cursor": "extra"},
    ],
)
def test_contradictory_flags(notion, make_reader, partial, where, flags):
    if where == "property":
        queue(notion, listing([]), properties={"X": prop(has_more=True)})
        notion.add("GET", PROP, ok(items() | flags))
    elif where == "children":
        queue(notion, listing([]) | flags)
    else:
        queue(notion, listing([node(1) | flags]))
    fails(make_reader(), allow_partial=partial)


@pytest.mark.parametrize("final", [False, True])
@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize(
    "bad",
    [
        False,
        {"id": "b", "type": "rollup", "rollup": {"type": "array", "array": [False]}},
        {"id": "b", "type": "people", "people": [{"object": [], "id": PAGE_ID}]},
        {"id": "b", "type": "formula", "formula": {"type": []}},
    ],
)
def test_validate_entire_anchor(notion, make_reader, final, partial, bad):
    fields = {"First": prop(has_more=True), "Tail": bad}
    if final:
        queue(notion, listing([]), final=ROOT | {"properties": fields})
    else:
        queue(notion, properties=fields)
        notion.add("GET", PROP, ok(items(cursor="more")))
    fails(make_reader(), allow_partial=partial, max_requests=3)
    assert [r.url.path for r in notion.requests] == (
        [PAGE, BODY, PAGE] if final else [PAGE]
    )


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("final", [False, True])
@pytest.mark.parametrize(
    "flags",
    [
        {"incomplete_reason": PROVIDER_TEXT},
        {"next_cursor": ""},
        {"next_url": "https://ignore.invalid"},
        {"has_more": True},
        {"has_more": 0},
        {"has_more": None},
    ],
)
def test_anchor_completion(notion, make_reader, partial, final, flags):
    bad = ROOT | flags
    notion.add("GET", PAGE, ok(ROOT if final else bad), ok(bad if final else ROOT))
    notion.add("GET", BODY, ok(listing([])))
    fails(make_reader(), allow_partial=partial)
    assert len(notion.requests) == (3 if final else 1)


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("late", [False, True])
def test_item_url(notion, make_reader, partial, late):
    queue(notion, listing([]), properties={"X": prop(has_more=True)})
    first = items(cursor="more")
    last = items()
    (last if late else first)["results"][0]["next_url"] = "https://ignore.invalid"
    notion.add("GET", PROP, ok(first), ok(last))
    fails(make_reader(), allow_partial=partial)
    assert len(notion.requests) == (3 if late else 2)


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("final", [False, True])
@pytest.mark.parametrize("nested", [False, True])
def test_inline_url(notion, make_reader, partial, final, nested):
    value = prop(next_url="https://ignore.invalid")
    if nested:
        value = {
            "id": "r",
            "type": "rollup",
            "rollup": {"type": "array", "array": [value]},
        }
    bad = ROOT | {"properties": {"X": value}}
    notion.add("GET", PAGE, ok(ROOT if final else bad), ok(bad if final else ROOT))
    notion.add("GET", BODY, ok(listing([])))
    fails(make_reader(), allow_partial=partial)
    assert len(notion.requests) == (3 if final else 1)


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("final", [False, True])
@pytest.mark.parametrize("array", [False, True])
def test_incomplete_rollup_url(notion, make_reader, partial, final, array):
    result = {
        "type": "number",
        "number": 1,
        "next_url": f"https://x.invalid/{PROVIDER_TEXT}",
    }
    if array:
        result = {"type": "array", "array": [prop(), result]}
    rollup = {
        "id": "r",
        "type": "rollup",
        "incomplete_reason": PROVIDER_TEXT,
        "rollup": result,
    }
    bad = ROOT | {"properties": {"X": rollup}}
    notion.add("GET", PAGE, ok(ROOT if final else bad), ok(bad if final else ROOT))
    notion.add("GET", BODY, ok(listing([])))
    fails(make_reader(), allow_partial=partial)
    assert len(notion.requests) == (3 if final else 1)


@pytest.mark.parametrize("partial", [False, True])
def test_incomplete_rollup_placeholders(notion, make_reader, partial):
    missing = {"id": "m", "type": "rollup", "incomplete_reason": PROVIDER_TEXT}
    opaque = missing | {"id": "o", "extra": {"next_url": "https://x.invalid"}}
    queue(notion, listing([]), properties={"M": missing, "O": opaque})
    if not partial:
        fails(make_reader(), "incomplete")
        return
    doc = make_reader().get_document(PAGE_ID, allow_partial=True)
    assert doc.properties == {}
    assert [issue.affected_id for issue in doc.issues] == ["m", "o"]


@pytest.mark.parametrize("partial", [False, True])
def test_list_url_only_on_nonterminal_metadata(notion, make_reader, partial):
    flags = {
        "has_more": False,
        "next_url": None,
        "next_cursor": None,
        "incomplete_reason": None,
    }
    preview = prop(**flags) | {"has_more": True}
    page = ROOT | flags | {"properties": {"X": preview}}
    raw = node(1) | flags
    notion.add("GET", PAGE, ok(page), ok(page))
    first = items(cursor="more")
    first["next_url"] = first["property_item"]["next_url"]
    first["results"][0].update(flags)
    notion.add("GET", PROP, ok(first), ok(items()))
    notion.add("GET", BODY, ok(listing([raw])))
    doc = make_reader().get_document(PAGE_ID, allow_partial=partial)
    assert doc.is_complete and doc.raw_page == page and doc.blocks[0].raw == raw
    assert doc.properties == {"X": prop(count=2, **flags)}
    assert notion.requests[2].url.params["start_cursor"] == "more"
    assert len(notion.requests) == 5


def test_non_string_id(notion, make_reader):
    with pytest.raises(ReadError) as caught:
        make_reader().get_document(None)
    assert caught.value.kind == "invalid" and not notion.requests


@pytest.mark.parametrize("custom", [False, True])
def test_subclass_id(notion, make_reader, custom):
    class Unhashable(str):
        __hash__ = None

    class NoFormatting(Unhashable):
        def __str__(self):
            raise AssertionError

        def __format__(self, spec):
            raise AssertionError

    spelling = PAGE_ID.upper().replace("-", "")
    page = f"/v1/pages/{spelling}"
    body = f"/v1/blocks/{spelling}/children"
    field = f"{page}/properties/{PID}"
    root = ROOT | {"properties": {"X": prop(has_more=True)}}
    notion.add("GET", page, ok(root), ok(root))
    notion.add("GET", field, ok(items(cursor="prop")), ok(items()))
    notion.add(
        "GET", body, ok(listing([], next_cursor="blocks")), ok(listing([node(1)]))
    )
    key = (NoFormatting if custom else Unhashable)(spelling)
    doc = make_reader().get_document(key)
    assert doc.is_complete and doc.page_id == PAGE_ID and doc.blocks
    assert doc.properties == {"X": prop(count=2, has_more=False)}
    paths = [page, field, field, body, body, page]
    assert [r.url.raw_path.split(b"?")[0].decode() for r in notion.requests] == paths
    assert notion.requests[2].url.params["start_cursor"] == "prop"
    assert notion.requests[4].url.params["start_cursor"] == "blocks"


def test_nested_cycle(notion, make_reader):
    parent = node(1, "toggle", True)
    queue(notion, listing([parent]))
    notion.add("GET", children(parent), ok(listing([node(1, parent=parent["id"])])))
    fails(make_reader(), allow_partial=True)
