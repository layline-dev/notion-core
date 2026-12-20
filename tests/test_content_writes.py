"""Socket-guarded end-to-end requests through the real SDK."""

import json

import httpx
import pytest

from notion_core import ReadError
from notion_core.writes import WriteError, open_writer
from tests.fake_notion import (
    BLOCK_ID,
    PAGE_ID,
    PROVIDER_TEXT,
    TOKEN,
    block,
    error,
    listing,
    ok,
    page,
)

pytestmark = pytest.mark.usefixtures("make_reader")
PARENT = {"page_id": PAGE_ID}
PARA = {"object": "block", "type": "paragraph", "paragraph": {"rich_text": []}}
LINE = {"object": "block", "type": "divider", "divider": {}}
ONE = {**PARA, "id": BLOCK_ID, "parent": {"type": "page_id", **PARENT}}
TWO = {**LINE, "id": block(2)["id"], "parent": ONE["parent"]}
PATH = f"/v1/blocks/{BLOCK_ID}"
APPEND = f"/v1/blocks/{PAGE_ID}/children"
TRASH = f"/v1/pages/{PAGE_ID}"
CREATED = {**page(), "parent": PARENT}


@pytest.mark.parametrize(
    "version,position",
    [
        ("2025-09-03", {"after": block(3)["id"]}),
        (
            "2026-12-01",
            {
                "position": {
                    "type": "after_block",
                    "after_block": {"id": block(3)["id"]},
                }
            },
        ),
    ],
)
def test_wire(make_reader, notion, version, position):
    items = [PARA, LINE]
    batch = listing([ONE, TWO], extra=1)
    notion.add("POST", "/v1/pages", ok(CREATED))
    notion.add("PATCH", APPEND, ok(batch), ok(batch))
    notion.add("PATCH", PATH, ok(ONE))
    notion.add("GET", PATH, ok(ONE))
    notion.add(
        "PATCH",
        TRASH,
        *(
            ok({"object": "page", "id": PAGE_ID, "in_trash": flag})
            for flag in (True, False)
        ),
    )
    with open_writer(token=TOKEN, notion_version=version) as w:
        assert (
            w.create_page(parent=PARENT, raw_properties={}, children=items) == CREATED
        )
        assert w.append_children(PAGE_ID, children=items, after=block(3)["id"]) == batch
        assert w.append_children(PAGE_ID, children=items) == batch
        assert (
            w.update_block(BLOCK_ID, raw_block={"paragraph": PARA["paragraph"]}) == ONE
        )
        for flag in (True, False):
            assert w.set_page_in_trash(PAGE_ID, in_trash=flag)["in_trash"] is flag
    assert make_reader(notion_version=version).get_block(BLOCK_ID) == ONE
    assert len(notion.requests) == 7
    assert all(
        r.headers["Notion-Version"] == version and not r.url.query
        for r in notion.requests
    )
    assert [notion.body(i) for i in range(6)] == [
        {"parent": PARENT, "properties": {}, "children": items},
        {"children": items, **position},
        {"children": items},
        {"paragraph": PARA["paragraph"]},
        {"in_trash": True},
        {"in_trash": False},
    ]


def nested(children):
    return {**PARA, "paragraph": {"rich_text": [], "children": children}}


@pytest.mark.parametrize(
    "call",
    [
        lambda w: w.create_page(parent=PARENT, raw_properties={}, children=[]),
        lambda w: w.append_children(PAGE_ID, children=[LINE] * 101),
        lambda w: w.append_children(PAGE_ID, children=[nested([LINE] * 101)]),
        lambda w: w.append_children(PAGE_ID, children=[nested([nested([LINE])])]),
        lambda w: w.append_children(PAGE_ID, children=[nested([LINE] * 100)] * 10),
        lambda w: w.append_children(PAGE_ID, children=[{"type": "file", "file": {}}]),
        lambda w: w.append_children(PAGE_ID, children=[LINE], after=BLOCK_ID),
        lambda w: w.append_children(PAGE_ID, children=[LINE], after=""),
        lambda w: w.append_children(TOKEN, children=[LINE]),
        lambda w: w.append_children(PAGE_ID, children=[]),
        lambda w: w.set_page_in_trash(PAGE_ID, in_trash=1),
        lambda w: w.update_block(
            BLOCK_ID, raw_block={"paragraph": {"children": [LINE]}}
        ),
        lambda w: w.update_block(
            BLOCK_ID,
            raw_block={
                "paragraph": {
                    "rich_text": [{"type": "text", "text": {"content": "😀" * 1001}}]
                }
            },
        ),
        lambda w: w.update_block(
            BLOCK_ID, raw_block={"paragraph": {}, "archived": True}
        ),
        lambda w: w.update_block(BLOCK_ID, raw_block=PARA),
        lambda w: w.update_block(BLOCK_ID, raw_block={"paragraph": {}, "quote": {}}),
        lambda w: w.update_block(BLOCK_ID, raw_block={"to_do": {"checked": 0}}),
        lambda w: w.update_block(BLOCK_ID, raw_block={"divider": {}}),
    ],
)
def test_invalid(notion, call):
    with (
        open_writer(token=TOKEN, notion_version="2027-01-01") as w,
        pytest.raises(WriteError) as caught,
    ):
        call(w)
    assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
    assert caught.value.__context__ is None
    assert not notion.requests


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
@pytest.mark.parametrize(
    "anchor", [PAGE_ID, PAGE_ID.replace("-", "").upper(), "", TOKEN, "bad/id"]
)
def test_anchor(notion, version, anchor):
    notion.add("PATCH", APPEND, ok(listing([ONE])))
    with (
        open_writer(token=TOKEN, notion_version=version) as w,
        pytest.raises(WriteError) as caught,
    ):
        w.append_children(PAGE_ID, children=[PARA], after=anchor)
    assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
    assert not notion.requests


def test_bad_targets(make_reader, notion):
    with open_writer(token=TOKEN) as w:
        for call in (
            lambda: w.update_block(TOKEN, raw_block={"to_do": {"checked": False}}),
            lambda: w.set_page_in_trash("bad", in_trash=False),
            lambda: w.append_children("bad", children=[LINE]),
        ):
            with pytest.raises(WriteError) as caught:
                call()
            assert caught.value.outcome == "not_sent"
    with pytest.raises(ReadError) as read:
        make_reader().get_block("bad")
    assert read.value.kind == "invalid"
    assert not notion.requests


@pytest.mark.parametrize(
    "fields",
    [
        {"has_more": True},
        {"has_more": 0},
        {"has_more": None},
        {"next_cursor": ""},
        {"next_url": TOKEN},
        {"incomplete_reason": False},
        {"request_status": {"type": "incomplete"}},
    ],
)
@pytest.mark.parametrize(
    "operation", ["get", "update", "append", "item", "trash", "create"]
)
def test_nonterminal(notion, make_reader, fields, operation):
    if operation == "get":
        notion.add("GET", PATH, ok(ONE | fields))
        with pytest.raises(ReadError) as read:
            make_reader().get_block(BLOCK_ID)
        expected = "incomplete" if "request_status" in fields else "malformed"
        assert read.value.kind == expected and read.value.__context__ is None
        assert len(notion.requests) == 1
        return
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as caught:
        if operation == "create":
            notion.add("POST", "/v1/pages", ok(CREATED | fields))
            w.create_page(parent=PARENT, raw_properties={}, children=[LINE])
        elif operation == "trash":
            notion.add(
                "PATCH",
                TRASH,
                ok({"object": "page", "id": PAGE_ID, "in_trash": True, **fields}),
            )
            w.set_page_in_trash(PAGE_ID, in_trash=True)
        elif operation == "update":
            notion.add("PATCH", PATH, ok(ONE | fields))
            w.update_block(BLOCK_ID, raw_block={"paragraph": PARA["paragraph"]})
        else:
            result = (
                listing([ONE]) | fields
                if operation == "append"
                else listing([ONE | fields])
            )
            notion.add("PATCH", APPEND, ok(result))
            w.append_children(PAGE_ID, children=[PARA])
    assert (caught.value.kind, caught.value.outcome) == ("malformed", "unknown")
    assert caught.value.__context__ is None and TOKEN not in str(caught.value)
    assert len(notion.requests) == 1


@pytest.mark.parametrize("key", ["page_id", "data_source_id"])
@pytest.mark.parametrize(
    "extra,uid",
    [
        ({}, PAGE_ID),
        ({}, PAGE_ID.replace("-", "").upper()),
        ({"block_id": BLOCK_ID}, page()["id"]),
        ({"workspace": False}, page()["id"]),
        ({"type": "block_id"}, page()["id"]),
        ({"unexpected": None}, page()["id"]),
        ({"database_id": BLOCK_ID}, page()["id"]),
    ],
)
def test_child_create_parent(notion, key, extra, uid):
    parent = {key: PAGE_ID}
    result = {**page(), "id": uid, "parent": parent | extra}
    notion.add("POST", "/v1/pages", ok(result))
    with open_writer(token=TOKEN) as w:
        if key == "data_source_id" and "database_id" in extra:
            assert (
                w.create_page(parent=parent, raw_properties={}, children=[LINE])
                == result
            )
        else:
            with pytest.raises(WriteError) as caught:
                w.create_page(parent=parent, raw_properties={}, children=[LINE])
            assert (caught.value.kind, caught.value.outcome) == ("malformed", "unknown")
            assert caught.value.__context__ is None
    assert [(r.method, r.url.path) for r in notion.requests] == [("POST", "/v1/pages")]


class MisleadingParentKey(str):
    __hash__ = str.__hash__

    def __eq__(self, other):
        return True

    def __len__(self):
        return 1

    def __str__(self):
        return "page_id"


@pytest.mark.parametrize("key", ["x" * 4096, "other"], ids=["oversized", "unknown"])
def test_invalid_parent_key_before_size(notion, monkeypatch, key):
    def unexpected_size(body):
        pytest.fail("invalid parent reached check_size")

    monkeypatch.setattr("notion_core._write_payloads.check_size", unexpected_size)
    parent: dict[str, str] = {MisleadingParentKey(key): PAGE_ID}
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as caught:
        w.create_page(parent=parent, raw_properties={}, children=[LINE])
    assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
    assert not notion.requests


@pytest.mark.parametrize("key", ["page_id", "data_source_id"])
def test_plain_parent_key_before_size(notion, monkeypatch, key):
    seen = []

    def observe(body):
        seen.extend(body["parent"])

    monkeypatch.setattr("notion_core._write_payloads.check_size", observe)
    parent: dict[str, str] = {MisleadingParentKey(key): PAGE_ID}
    result = {**page(), "parent": {key: PAGE_ID}}
    notion.add("POST", "/v1/pages", ok(result))
    with open_writer(token=TOKEN) as w:
        assert (
            w.create_page(parent=parent, raw_properties={}, children=[LINE]) == result
        )
    assert seen == [key] and type(seen[0]) is str
    assert notion.body(0)["parent"] == {key: PAGE_ID}


def test_child_create_typed_source(notion):
    parent = {"data_source_id": PAGE_ID}
    result = {
        **page(),
        "parent": {**parent, "type": "data_source_id", "database_id": BLOCK_ID},
    }
    notion.add("POST", "/v1/pages", ok(result))
    with open_writer(token=TOKEN) as w:
        assert (
            w.create_page(parent=parent, raw_properties={}, children=[LINE]) == result
        )
    assert len(notion.requests) == 1


def test_minimal_update_retry_and_terminal_defaults(notion, make_reader):
    body = {"to_do": {"checked": False}}
    item = {
        "object": "block",
        "type": "to_do",
        "id": BLOCK_ID,
        **body,
        "next_url": None,
        "has_more": False,
        "incomplete_reason": None,
    }
    envelope = {"object": "list", "results": [ONE]}
    notion.add("PATCH", APPEND, ok(envelope))
    notion.add("PATCH", PATH, ok(item))
    notion.add("GET", PATH, error(503), ok(item))
    with open_writer(token=TOKEN) as w:
        assert w.update_block(BLOCK_ID, raw_block=body) == item
        assert notion.body(0) == body
        assert w.append_children(PAGE_ID, children=[PARA]) == envelope
    assert make_reader(max_attempts=2).get_block(BLOCK_ID) == item
    assert [r.method for r in notion.requests] == ["PATCH", "PATCH", "GET", "GET"]


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01", None])
def test_exact_patch_limit(notion, version):
    def span(value):
        return {"type": "text", "text": {"content": value}}

    tail = span("")
    rich = [span("\x01" * 2000)] * 41 + [tail]
    patch = {"paragraph": {"rich_text": rich}}
    children = [PARA | patch]
    anchor = block(3)["id"]
    position = (
        {"after": anchor}
        if version == "2025-09-03"
        else {"position": {"type": "after_block", "after_block": {"id": anchor}}}
    )
    body = {"children": children, **position} if version else patch
    remaining = 500_000 - len(
        httpx.Request("PATCH", "https://example.org", json=body).content
    )
    units, extra = divmod(remaining, 6)
    tail["text"]["content"] = "\x01" * units + "x" * extra
    assert len(tail["text"]["content"]) < 2000
    notion.add(
        "PATCH", APPEND if version else PATH, ok(listing([ONE]) if version else ONE)
    )
    with open_writer(token=TOKEN, notion_version=version or "2025-09-03") as w:

        def send():
            if version:
                return w.append_children(PAGE_ID, children=children, after=anchor)
            return w.update_block(BLOCK_ID, raw_block=patch)

        send()
        tail["text"]["content"] += "x"
        with pytest.raises(WriteError) as caught:
            send()
    assert caught.value.outcome == "not_sent"
    assert [len(r.content) for r in notion.requests] == [500_000]


@pytest.mark.parametrize("operation", ["append", "update", "create"])
def test_bounded_alias_snapshot(notion, monkeypatch, operation):
    # Small input, but too large when expanded. Do not decode an oversized snapshot.
    loads = json.loads
    sizes = []

    def observe(data, **kwargs):
        sizes.append(len(data))
        return loads(data, **kwargs)

    monkeypatch.setattr(json, "loads", observe)
    span = {"type": "text", "text": {"content": "\x01" * 2000}}

    class CountedSpans(list):
        visited = 0

        def __iter__(self):
            for item in super().__iter__():
                self.visited += 1
                yield item

    spans = CountedSpans([span] * 100)
    content = {"paragraph": {"rich_text": spans}}
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as caught:
        if operation == "create":
            w.create_page(parent=PARENT, raw_properties=content, children=[LINE])
        elif operation == "update":
            w.update_block(BLOCK_ID, raw_block=content)
        else:
            w.append_children(PAGE_ID, children=[PARA | content] * 2)
    assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
    assert not notion.requests
    assert 0 < spans.visited < len(spans)
    assert all(size <= 500_000 for size in sizes)


@pytest.mark.parametrize("operation", ["append", "update", "create"])
@pytest.mark.parametrize("as_key", [True, False])
def test_bound_before_json_escape(notion, monkeypatch, operation, as_key):
    class Misleading(str):
        def __len__(self):
            return 1

        def __str__(self):
            return "small"

    large = Misleading("x" * 500_001)
    escape = json.encoder.encode_basestring
    oversized = []

    def observe(value):
        if str.__len__(value) > 500_000:
            oversized.append(True)
        return escape(value)

    monkeypatch.setattr(json.encoder, "encode_basestring", observe)
    text = {large: "ok"} if as_key else {"content": large}
    patch = {"paragraph": {"rich_text": [{"type": "text", "text": text}]}}
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as caught:
        if operation == "create":
            w.create_page(parent=PARENT, raw_properties=patch, children=[LINE])
        elif operation == "update":
            w.update_block(BLOCK_ID, raw_block=patch)
        else:
            w.append_children(PAGE_ID, children=[PARA | patch])
    assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
    assert not oversized and not notion.requests


def test_nested_property_key_collision(notion):
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as caught:
        w.create_page(
            parent=PARENT, raw_properties={"x": {1: True, "1": False}}, children=[LINE]
        )
    assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
    assert not notion.requests


def test_child_create_never_calls_key_strip(notion):
    class Trap(str):
        def strip(self, chars=None):
            pytest.fail("called supplied strip before snapshot")

    notion.add("POST", "/v1/pages", ok(CREATED))
    with open_writer(token=TOKEN) as w:
        props = {Trap("Title"): {}}
        assert (
            w.create_page(parent=PARENT, raw_properties=props, children=[LINE])
            == CREATED
        )
    assert notion.body(0)["properties"] == {"Title": {}}


@pytest.mark.parametrize("as_key", [True, False])
def test_control_string_escaped_in_chunks(notion, monkeypatch, as_key):
    escape = json.encoder.encode_basestring
    sizes = []

    def observe(value):
        if "\x01" in value:
            sizes.append(len(value))
        return escape(value)

    monkeypatch.setattr(json.encoder, "encode_basestring", observe)
    controls = "\x01" * 90_000
    prop = {controls: "ok"} if as_key else {"value": controls}
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as caught:
        w.create_page(parent=PARENT, raw_properties={"x": prop}, children=[LINE])
    assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
    assert sizes and max(sizes) <= 4096 and sum(sizes) < len(controls)
    assert not notion.requests


def test_child_create_blank_property_subclass(notion):
    class Blank(str):
        def strip(self, chars=None):
            return "name"

    notion.add("POST", "/v1/pages", ok(CREATED))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as caught:
        w.create_page(parent=PARENT, raw_properties={Blank(" "): {}}, children=[LINE])
    assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
    assert not notion.requests


@pytest.mark.parametrize(
    "fields", [{}, {"has_children": True}, {"has_children": False}]
)
def test_nested_receipt(notion, fields):
    children = [LINE, nested([LINE])]
    batch = listing([TWO | {"has_children": False}, ONE | fields])
    notion.add("PATCH", APPEND, ok(batch))
    with open_writer(token=TOKEN) as w:
        if fields.get("has_children") is False:
            with pytest.raises(WriteError) as caught:
                w.append_children(PAGE_ID, children=children)
            assert (caught.value.kind, caught.value.outcome) == ("malformed", "unknown")
        else:
            assert w.append_children(PAGE_ID, children=children) == batch
    assert [(r.method, r.url.path) for r in notion.requests] == [("PATCH", APPEND)]
    assert notion.body(0) == {"children": children}


def test_limits(notion):
    children = [nested([LINE] * 9)] * 100
    body = {
        "parent": PARENT,
        "properties": {"x": {"value": "x" * 4095 + '\\😀"\x01\n' * 1000}},
        "children": children,
    }
    space = 500_000 - len(
        httpx.Request("POST", "https://example.org", json=body).content
    )
    props = body["properties"]
    props["x"]["value"] += "x" * space
    notion.add("POST", "/v1/pages", ok(CREATED))
    with open_writer(token=TOKEN) as w:
        assert (
            w.create_page(parent=PARENT, raw_properties=props, children=children)
            == CREATED
        )
        assert notion.body(0) == body
        props["x"]["value"] += "x"
        with pytest.raises(WriteError) as caught:
            w.create_page(parent=PARENT, raw_properties=props, children=children)
    assert caught.value.outcome == "not_sent"
    assert [len(r.content) for r in notion.requests] == [500_000]


@pytest.mark.parametrize(
    "reply,outcome",
    [
        (httpx.ReadTimeout(TOKEN), "unknown"),
        (httpx.RemoteProtocolError(TOKEN), "unknown"),
        (error(307, headers={"location": "https://example.org"}), "unknown"),
        (error(429, "rate_limited"), "rejected"),
        (error(503), "unknown"),
        (ok({}), "unknown"),
        (httpx.Response(200, content=b"{"), "unknown"),
    ],
)
@pytest.mark.parametrize(
    "path,call",
    [
        (APPEND, lambda w: w.append_children(PAGE_ID, children=[LINE])),
        (
            PATH,
            lambda w: w.update_block(BLOCK_ID, raw_block={"to_do": {"checked": False}}),
        ),
        (TRASH, lambda w: w.set_page_in_trash(PAGE_ID, in_trash=True)),
        (
            "/v1/pages",
            lambda w: w.create_page(parent=PARENT, raw_properties={}, children=[LINE]),
        ),
    ],
)
def test_no_replay(notion, path, call, reply, outcome):
    notion.add("POST" if path == "/v1/pages" else "PATCH", path, reply)
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as caught:
        call(w)
    exc = caught.value
    assert exc.outcome == outcome and exc.__context__ is exc.__cause__ is None
    for secret in (TOKEN, PROVIDER_TEXT):
        assert secret not in f"{exc} {vars(exc)}"
    assert len(notion.requests) == 1


@pytest.mark.parametrize(
    "batch",
    [
        listing([ONE]),
        listing([ONE, TWO], next_cursor="more"),
        listing([ONE, TWO], request_status={"type": "incomplete"}),
        listing([TWO, ONE]),
        listing([ONE, {**TWO, "id": BLOCK_ID.replace("-", "")}]),
        listing([ONE, {**TWO, "parent": {"block_id": BLOCK_ID}}]),
        listing(
            [ONE, {**TWO, "parent": {"type": "page_id", "page_id": page(2)["id"]}}]
        ),
        listing([ONE, {**TWO, "parent": None}]),
        listing([ONE, {**TWO, "id": None}]),
        listing([ONE, {**TWO, "divider": None}]),
    ],
)
def test_bad_batch(notion, batch):
    notion.add("PATCH", APPEND, ok(batch))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as caught:
        w.append_children(PAGE_ID, children=[PARA, LINE])
    assert (caught.value.kind, caught.value.outcome) == ("malformed", "unknown")
    assert len(notion.requests) == 1


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"in_trash": 1},
        {"in_trash": False},
        {"in_trash": True, "archived": False},
        {"in_trash": True, "id": BLOCK_ID},
    ],
)
def test_bad_trash(notion, fields):
    notion.add("PATCH", TRASH, ok({"object": "page", "id": PAGE_ID, **fields}))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as caught:
        w.set_page_in_trash(PAGE_ID, in_trash=True)
    assert caught.value.outcome == "unknown"


@pytest.mark.parametrize(
    "fields",
    [
        {"id": PAGE_ID},
        {"object": "page"},
        {"id": None},
        {"type": "quote"},
        {"paragraph": None},
    ],
)
def test_wrong_block(make_reader, notion, fields):
    notion.add("GET", PATH, ok({**ONE, **fields}))
    notion.add("PATCH", PATH, ok({**ONE, **fields}))
    with pytest.raises(ReadError) as read:
        make_reader().get_block(BLOCK_ID)
    assert read.value.kind == "malformed" and read.value.__context__ is None
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as caught:
        w.update_block(BLOCK_ID, raw_block={"paragraph": PARA["paragraph"]})
    assert caught.value.outcome == "unknown"
