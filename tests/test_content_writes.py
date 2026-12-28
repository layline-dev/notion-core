"""Socket-guarded end-to-end requests through the real SDK."""

import json
from collections.abc import Mapping
from types import MappingProxyType

import httpx
import pytest

from notion_core import ReadError, _responses, blocks, media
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


UPLOAD = {"type": "file_upload", "file_upload": {"id": BLOCK_ID}}
HOSTED = {"type": "file", "file": {"url": "https://example.invalid/file?sig=a"}}


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
@pytest.mark.parametrize("kind", ["image", "file"])
def test_media_placement(notion, version, kind):
    child = {"type": kind, kind: UPLOAD}
    result = {**block(), "parent": ONE["parent"], "type": kind, kind: HOSTED}
    props = {"Files": {"files": [{**UPLOAD, "name": "photo"}]}}
    notion.add("PATCH", APPEND, ok(listing([result])))
    receipt = {"object": "page", "id": PAGE_ID, "cover": HOSTED}
    notion.add("PATCH", TRASH, ok(receipt), ok(receipt))
    notion.add("POST", "/v1/pages", ok(CREATED))
    with open_writer(token=TOKEN, notion_version=version) as w:
        w.append_children(PAGE_ID, children=[child])
        assert w.update_page_cover(PAGE_ID, cover=UPLOAD) == receipt
        w.update_page_properties(PAGE_ID, raw_properties=props)
        w.create_page(parent=PARENT, raw_properties=props, children=[child])
    assert [notion.body(i) for i in range(4)] == [
        {"children": [child]},
        {"cover": UPLOAD},
        {"properties": props},
        {"properties": props, "children": [child], "parent": PARENT},
    ]


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        HOSTED,
        {**UPLOAD, "external": {}},
        {**UPLOAD, "file_upload": {"id": "bad"}},
    ],
)
def test_invalid_cover(notion, bad):
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.update_page_cover(PAGE_ID, cover=bad)
    assert exc.value.outcome == "not_sent" and not notion.requests


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {**UPLOAD, "file_upload": {"id": PAGE_ID}},
        {"type": "file", "file": {}},
    ],
)
def test_uncertain_media(notion, bad):
    notion.add("PATCH", TRASH, ok({"object": "page", "id": PAGE_ID, "cover": bad}))
    notion.add(
        "PATCH",
        APPEND,
        ok(
            listing(
                [{**block(), "parent": ONE["parent"], "type": "image", "image": bad}]
            )
        ),
    )
    with open_writer(token=TOKEN) as w:
        with pytest.raises(WriteError) as exc:
            w.update_page_cover(PAGE_ID, cover=UPLOAD)
        assert exc.value.outcome == "unknown" and exc.value.upload_id == BLOCK_ID
        with pytest.raises(WriteError) as exc:
            w.append_children(PAGE_ID, children=[{"type": "image", "image": UPLOAD}])
        assert (exc.value.outcome, exc.value.stage, exc.value.upload_id) == (
            "unknown",
            "attach",
            BLOCK_ID,
        )
    assert len(notion.requests) == 2


@pytest.mark.parametrize(
    "kind,builder", [("image", media.image_block), ("file", media.file_block)]
)
def test_caption_placement(notion, kind, builder):
    child = builder(media.UploadReference(BLOCK_ID), caption="Photo")
    result = {**block(), "parent": ONE["parent"], "type": kind, kind: HOSTED}
    notion.add("PATCH", APPEND, ok(listing([result])))
    with open_writer(token=TOKEN) as writer:
        writer.append_children(PAGE_ID, children=[child])
    caption = [{"type": "text", "text": {"content": "Photo"}}]
    expected = {"object": "block", "type": kind, kind: {**UPLOAD, "caption": caption}}
    assert notion.body(0) == {"children": [expected]}


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
@pytest.mark.parametrize("key", ["page_id", "data_source_id"])
@pytest.mark.parametrize(
    "uid,extra",
    [
        (PAGE_ID, None),
        (PAGE_ID.replace("-", "").upper(), {}),
        (page()["id"], {"block_id": BLOCK_ID}),
        (page()["id"], {"workspace": False}),
        (page()["id"], {"database_id": BLOCK_ID}),
        (page()["id"], None),
        (page()["id"], {}),
    ],
)
def test_files_create_parent(notion, version, key, uid, extra):
    parent = {key: PAGE_ID}
    props = {"Files": {"files": [media.files_entry(media.UploadReference(BLOCK_ID))]}}
    result = {**page(), "id": uid}
    if extra is not None:
        result["parent"] = {"type": key, **parent, **extra}
    notion.add("POST", "/v1/pages", ok(result))
    with open_writer(token=TOKEN, notion_version=version) as writer:
        if uid == page()["id"] and (
            not extra or (key == "data_source_id" and "database_id" in extra)
        ):
            assert writer.create_page(parent=parent, raw_properties=props) == result
        else:
            with pytest.raises(WriteError) as caught:
                writer.create_page(parent=parent, raw_properties=props)
            failure = caught.value
            assert (failure.kind, failure.outcome) == ("malformed", "unknown")
            assert (failure.stage, failure.upload_id) == ("attach", BLOCK_ID)
    assert [(r.method, r.url.path) for r in notion.requests] == [("POST", "/v1/pages")]
    assert notion.body(0) == {"parent": parent, "properties": props}


@pytest.mark.parametrize("creating", [False, True])
@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_incomplete_files_receipt(notion, creating, version):
    first = BLOCK_ID.replace("-", "").upper()
    alias = {**UPLOAD, "file_upload": {"id": first}}
    props = {"Files": {"files": [alias, UPLOAD]}}
    if creating:
        notion.add("POST", "/v1/pages", ok(dict(CREATED, has_more=True)))
    else:
        notion.add("PATCH", TRASH, ok(dict(page(), id=PAGE_ID, has_more=True)))
    with (
        open_writer(token=TOKEN, notion_version=version) as writer,
        pytest.raises(WriteError) as exc,
    ):
        if creating:
            writer.create_page(parent=PARENT, raw_properties=props)
        else:
            writer.update_page_properties(PAGE_ID, raw_properties=props)
    failure = exc.value
    assert (failure.stage, failure.upload_id) == ("attach", first)
    assert failure.outcome == "unknown" and len(notion.requests) == 1


@pytest.mark.parametrize("distinct", [False, True])
def test_nested_attachment_identity(notion, distinct):
    children = [nested([{"type": "image", "image": UPLOAD}])]
    if distinct:
        other = {**UPLOAD, "file_upload": {"id": PAGE_ID}}
        children.append({"type": "file", "file": other})
    notion.add("PATCH", APPEND, ok(listing([])))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.append_children(PAGE_ID, children=children)
    assert (exc.value.stage, exc.value.outcome) == ("attach", "unknown")
    assert exc.value.upload_id == (None if distinct else BLOCK_ID)
    assert len(notion.requests) == 1


def test_equivalent_upload_receipt(notion):
    alias = BLOCK_ID.replace("-", "").upper()
    cover = {**UPLOAD, "file_upload": {"id": alias}}
    receipt = {"object": "page", "id": PAGE_ID, "cover": cover}
    notion.add("PATCH", TRASH, ok(receipt))
    with open_writer(token=TOKEN) as w:
        assert w.update_page_cover(PAGE_ID, cover=UPLOAD) == receipt
    assert notion.body(0) == {"cover": UPLOAD}


def test_files_byte_limit(notion):
    props = {"Files": {"files": [UPLOAD]}, "Other": {"text": "x" * 499_990}}
    with open_writer(token=TOKEN) as w:
        with pytest.raises(WriteError) as exc:
            w.update_page_properties(PAGE_ID, raw_properties=props)
        assert exc.value.outcome == "not_sent"
        with pytest.raises(WriteError) as exc:
            w.create_page(parent=PARENT, raw_properties=props)
        assert exc.value.outcome == "not_sent"
    assert not notion.requests


class DisguisedInt(int):
    @property
    def __class__(self):
        return bool


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_trash_rejects_disguised_int(notion, version):
    notion.add("PATCH", TRASH, ok({"object": "page", "id": PAGE_ID, "in_trash": True}))
    with (
        open_writer(token=TOKEN, notion_version=version) as w,
        pytest.raises(WriteError) as caught,
    ):
        w.set_page_in_trash(PAGE_ID, in_trash=DisguisedInt(1))
    assert not notion.requests
    assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
    assert caught.value.__context__ is caught.value.__cause__ is None


def test_to_do_rejects_disguised_int():
    with pytest.raises(ValueError):
        blocks.to_do("x", checked=DisguisedInt(1))


class DisguisedID(str):
    def replace(self, *args, **kwargs):
        return block(8)["id"].replace("-", "")


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
@pytest.mark.parametrize("field", ["parent", "after", "receipt"])
def test_uuid_identity(notion, version, field):
    parent = DisguisedID(PAGE_ID) if field == "parent" else PAGE_ID
    uid = BLOCK_ID if field == "receipt" else PAGE_ID
    anchor = uid.upper().replace("-", "")
    if field != "parent":
        anchor = DisguisedID(anchor)
    notion.add("PATCH", APPEND, ok(listing([ONE])))
    with (
        open_writer(token=TOKEN, notion_version=version) as w,
        pytest.raises(WriteError) as caught,
    ):
        w.append_children(parent, children=[PARA], after=anchor)
    if field == "receipt":
        assert (caught.value.kind, caught.value.outcome) == ("malformed", "unknown")
        assert len(notion.requests) == 1
        body = notion.body(0)
        sent = body.get("after") or body["position"]["after_block"]["id"]
        assert sent == anchor
    else:
        assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
        assert not notion.requests


def test_plain_id_paths_and_receipts(make_reader, notion):
    class Target(DisguisedID):
        def __str__(self):
            return PAGE_ID

        def __format__(self, spec):
            return PAGE_ID

    uid = BLOCK_ID.upper().replace("-", "")
    target = Target(uid)
    path = f"/v1/blocks/{uid}"
    notion.add("GET", path, ok(ONE))
    notion.add("PATCH", path, ok(ONE))
    notion.add("POST", "/v1/pages", ok(CREATED))
    with open_writer(token=TOKEN) as w:
        w.create_page(parent={"page_id": DisguisedID(PAGE_ID)}, raw_properties={})
        assert w.update_block(target, raw_block={"paragraph": PARA["paragraph"]}) == ONE
    assert make_reader().get_block(target) == ONE
    assert notion.body(0)["parent"] == PARENT
    assert [r.url.path for r in notion.requests] == ["/v1/pages", path, path]


def test_writer_uses_validated_header_value(notion):
    class Header(str):
        def __format__(self, spec):
            return "other"

    notion.add("PATCH", APPEND, ok(listing([ONE])))
    with open_writer(token=Header(TOKEN)) as w:
        w.append_children(PAGE_ID, children=[PARA])
    assert notion.requests[0].headers["Authorization"] == f"Bearer {TOKEN}"


def test_position_matches_header(notion):
    class Revision(str):
        def __eq__(self, other):
            return True

    notion.add("PATCH", APPEND, ok(listing([ONE])))
    with open_writer(token=TOKEN, notion_version=Revision("2026-12-01")) as w:
        w.append_children(PAGE_ID, after=block(2)["id"], children=[PARA])
    assert notion.requests[0].headers["Notion-Version"] == "2026-12-01"
    assert notion.body(0)["position"]["after_block"] == {"id": TWO["id"]}


def test_snapshot_each_child_before_resuming_iterator(notion):
    class Children(list):
        def __iter__(self):
            child = PARA.copy()
            yield child
            child.clear()
            child.update(LINE)
            yield child

    notion.add("POST", "/v1/pages", ok(CREATED))
    with open_writer(token=TOKEN) as w:
        w.create_page(parent=PARENT, raw_properties={}, children=Children())
    assert notion.body(0)["children"] == [PARA, LINE]


def nested(children):
    return {**PARA, "paragraph": {"rich_text": [], "children": children}}


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_child_mappings(notion, version):
    class SingleRead(Mapping):
        def __len__(self):
            pytest.fail("unexpected length lookup")

        def __iter__(self):
            return iter(LINE)

        def __getitem__(self, key):
            return remaining.pop(key)

    remaining = LINE.copy()
    notion.add("PATCH", APPEND, ok(listing([TWO])))
    notion.add("POST", "/v1/pages", ok(CREATED))
    with open_writer(token=TOKEN, notion_version=version) as w:
        w.append_children(PAGE_ID, children=[MappingProxyType(blocks.divider())])
        w.create_page(
            parent=PARENT, raw_properties={}, children=[nested([SingleRead()])]
        )
    assert not remaining
    assert notion.body(0) == {"children": [LINE]}
    assert notion.body(1)["children"] == [nested([LINE])]


def test_child_mapping_boundaries(notion):
    class Duplicate(Mapping):
        def __len__(self):
            return len(LINE) + 1

        def __iter__(self):
            yield from LINE
            yield "type"

        def __getitem__(self, key):
            return LINE[key]

    cyclic = nested([])
    proxy = MappingProxyType(cyclic)
    cyclic["paragraph"]["children"].append(proxy)
    with open_writer(token=TOKEN) as w:
        for item in (Duplicate(), proxy, {**LINE, "divider": MappingProxyType({})}):
            with pytest.raises(WriteError) as caught:
                w.append_children(PAGE_ID, children=[item])
            assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
        for children in (None, [LINE]):
            with pytest.raises(WriteError) as caught:
                w.create_page(
                    parent=PARENT,
                    raw_properties={"x": MappingProxyType({})},
                    children=children,
                )
            assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
    assert not notion.requests


@pytest.mark.parametrize("reported", [0, 101, None])
def test_actual_children(notion, reported):
    class Children(list):
        def __len__(self):
            if reported is None:
                raise RuntimeError
            return reported

    expected = [LINE] * 100
    props = {"x": {"children": [1] * 101, "rich_text": [2] * 101}}
    notion.add("POST", "/v1/pages", ok(CREATED))
    with open_writer(token=TOKEN) as w:
        w.create_page(parent=PARENT, raw_properties=props, children=Children(expected))
    assert notion.body(0) == {
        "properties": props,
        "parent": PARENT,
        "children": expected,
    }


@pytest.mark.parametrize("hint", [0, 101, None])
def test_ignore_iterator_hint(notion, hint):
    consulted = []

    class Iterator:
        def __init__(self):
            self.items = iter([LINE])

        def __iter__(self):
            return self

        def __next__(self):
            return next(self.items)

        def __length_hint__(self):
            consulted.append(hint)
            if hint is None:
                raise RuntimeError
            return hint

    class Children(list):
        def __iter__(self):
            return Iterator()

    notion.add("PATCH", APPEND, ok(listing([TWO])))
    with open_writer(token=TOKEN) as w:
        w.append_children(PAGE_ID, children=Children())
    assert not consulted
    assert notion.body(0) == {"children": [LINE]}


@pytest.mark.parametrize("base", [list, tuple])
@pytest.mark.parametrize("field", ["root", "children", "rich_text", "update"])
@pytest.mark.parametrize("stop", [1, 101])
def test_array_consumption(notion, base, field, stop):
    span = {"type": "text", "text": {"content": "x"}}

    class Extra(dict):
        def items(self):
            pytest.fail("expanded element 101")

    class Items(base):
        def __len__(self):
            return 1

        def __iter__(self):
            for index in range(stop):
                item = LINE if field in ("root", "children") else span
                yield Extra(item) if index == 100 else item
            if stop == 101:
                pytest.fail("requested element 102")
            raise RuntimeError("interrupted")

    values = Items()
    patch = {"paragraph": {"rich_text": values}}
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as caught:
        if field == "root":
            w.append_children(PAGE_ID, children=values)
        elif field == "update":
            w.update_block(BLOCK_ID, raw_block=patch)
        else:
            item = nested(values) if field == "children" else PARA | patch
            w.create_page(parent=PARENT, raw_properties={}, children=[item, item])
    assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
    assert caught.value.__context__ is None
    assert not notion.requests


@pytest.mark.parametrize("base", [str, bytes, bytearray])
def test_non_array_children(notion, base):
    class Trap(base):
        def __iter__(self):
            pytest.fail("iterated scalar")

    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as caught:
        w.append_children(PAGE_ID, children=Trap(1))
    assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
    assert not notion.requests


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
        lambda w: w.append_children(PAGE_ID, children=[nested([])]),
        lambda w: w.append_children(PAGE_ID, children=memoryview(b"x")),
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


@pytest.mark.parametrize("operation", ["create", "update"])
def test_root_mapping_stops_at_duplicate(notion, operation):
    class Repeated(dict):
        def __iter__(self):
            yield "paragraph"
            yield "paragraph"
            pytest.fail("read past duplicate key")

    data = Repeated(paragraph={"rich_text": []})
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as caught:
        if operation == "create":
            w.create_page(parent=PARENT, raw_properties=data, children=[LINE])
        else:
            w.update_block(BLOCK_ID, raw_block=data)
    assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
    assert not notion.requests


@pytest.mark.parametrize("create", [True, False])
def test_blank_property_name_without_children(notion, create):
    class Blank(str):
        def strip(self, chars=None):
            return "name"

    props = {Blank(" "): {}}
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as caught:
        if create:
            w.create_page(parent=PARENT, raw_properties=props)
        else:
            w.update_page_properties(PAGE_ID, raw_properties=props)
    assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
    assert not notion.requests


@pytest.mark.parametrize("children", [None, [LINE]])
def test_invalid_property_not_expanded(notion, children):
    class Invalid(list):
        def __iter__(self):
            pytest.fail("expanded a non-mapping property")

    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as caught:
        w.create_page(parent=PARENT, raw_properties={"x": Invalid()}, children=children)
    assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
    assert not notion.requests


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
    "reply,kind,outcome",
    [
        (httpx.ReadTimeout(TOKEN), "transient", "unknown"),
        (httpx.RemoteProtocolError(TOKEN), "transient", "unknown"),
        (error(307, headers={"location": "https://example.org"}), "fatal", "unknown"),
        (error(400, "validation_error"), "invalid", "rejected"),
        (error(403, TOKEN), "denied", "rejected"),
        (error(408), "fatal", "unknown"),
        (error(409, "conflict_error"), "transient", "rejected"),
        (error(429, "rate_limited"), "limited", "rejected"),
        (error(429, "public_api_request_blocked"), "blocked", "rejected"),
        (error(503), "transient", "unknown"),
        (error(529, "rate_limited"), "limited", "unknown"),
        (ok({}), "malformed", "unknown"),
        (httpx.Response(200, content=b"{"), "transient", "unknown"),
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
        ("/v1/pages", lambda w: w.create_page(parent=PARENT, raw_properties={})),
        (TRASH, lambda w: w.update_page_properties(PAGE_ID, raw_properties={"x": {}})),
        (TRASH, lambda w: w.set_page_in_trash(PAGE_ID, in_trash=False)),
    ],
)
@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_no_replay(notion, caplog, path, call, reply, kind, outcome, version):
    caplog.set_level("DEBUG")
    method = "POST" if path == "/v1/pages" else "PATCH"
    notion.add(method, path, reply)
    with (
        open_writer(token=TOKEN, notion_version=version) as w,
        pytest.raises(WriteError) as caught,
    ):
        call(w)
    exc = caught.value
    assert (exc.kind, exc.outcome) == (kind, outcome)
    assert exc.__context__ is exc.__cause__ is None
    for secret in (TOKEN, PROVIDER_TEXT):
        assert secret not in f"{exc} {exc!r} {vars(exc)} {caplog.text}"
    assert [(r.method, r.url.path) for r in notion.requests] == [(method, path)]
    assert notion.requests[0].headers["Notion-Version"] == version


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


def test_wrong_block_type(make_reader, notion):
    quote = {
        "object": "block",
        "id": BLOCK_ID,
        "type": "quote",
        "quote": {"rich_text": []},
        "parent": ONE["parent"],
    }
    notion.add("PATCH", PATH, ok(quote))
    notion.add("GET", PATH, ok(quote))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as caught:
        w.update_block(BLOCK_ID, raw_block={"paragraph": PARA["paragraph"]})
    assert (caught.value.kind, caught.value.outcome) == ("malformed", "unknown")
    assert [(r.method, r.url.path) for r in notion.requests] == [("PATCH", PATH)]
    assert notion.body(0) == {"paragraph": {"rich_text": []}}
    assert make_reader().get_block(BLOCK_ID) == quote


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


# A positioned append of one simple paragraph can be answered with neighbors.
WORDS = "Quarterly notes"
LINK = "https://example.org/notes"
ANCHOR = block(3)["id"]
WANTED = blocks.paragraph([blocks.text(WORDS, bold=True, link=LINK)])
VERSIONS = pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])


def stored(number, content=WORDS, *, bold=True, link=LINK, **fields):
    """A paragraph as Notion returns it, with derived and audit fields."""
    span = {
        "type": "text",
        "text": {"content": content, "link": {"url": link} if link else None},
        "annotations": {
            "bold": bold,
            "italic": False,
            "strikethrough": False,
            "underline": False,
            "code": False,
            "color": "default",
        },
        "plain_text": content,
        "href": link,
    }
    user = {"object": "user", "id": "00000000-0000-4000-8000-0000000000c1"}
    return {
        "object": "block",
        "id": block(number)["id"],
        "parent": {"type": "page_id", "page_id": PAGE_ID},
        "created_time": "2026-01-02T03:04:05.000Z",
        "last_edited_time": "2026-01-02T03:04:05.000Z",
        "created_by": user,
        "last_edited_by": user,
        "has_children": False,
        "archived": False,
        "in_trash": False,
        "type": "paragraph",
        "paragraph": {"rich_text": [span], "color": "default"},
        **fields,
    }


def respan(item, **changes):
    span = item["paragraph"]["rich_text"][0]
    return {**item, "paragraph": {**item["paragraph"], "rich_text": [span | changes]}}


MENTION = {
    "type": "mention",
    "mention": {"type": "date", "date": {"start": "2026-01-02"}},
    "plain_text": WORDS,
    "href": None,
}
EQUATION = {"type": "equation", "equation": {"expression": "e=mc^2"}}


def spanned(number, *spans, **data):
    """A stored paragraph holding exactly the given spans."""
    item = stored(number)
    return {**item, "paragraph": {**item["paragraph"], "rich_text": [*spans], **data}}


def other(number, kind="divider"):
    data = {} if kind == "divider" else {"rich_text": [], "color": "default"}
    return {
        **block(number),
        "parent": {"type": "page_id", "page_id": PAGE_ID},
        "type": kind,
        kind: data,
    }


@VERSIONS
@pytest.mark.parametrize(
    "results",
    [
        [stored(3, "Earlier"), stored(4), stored(5, "Later")],
        [
            stored(4),
            stored(5, "Later"),
            other(6, "heading_2"),
            other(7),
            stored(8, bold=False),
            stored(9, link=None),
        ],
        [stored(2, "Before"), stored(3, "Earlier"), stored(4)],
        [stored(3), stored(4), other(5)],
        [other(5), stored(4), stored(6, WORDS + " ")],
        [
            stored(4),
            {**stored(5), "paragraph": {"rich_text": [MENTION], "color": "default"}},
        ],
        [stored(3, "Earlier"), stored(4), spanned(5, EQUATION, MENTION, color="red")],
        [stored(4), spanned(5, {"type": "future", "future": {}}), other(6)],
    ],
    ids=[
        "anchor-first",
        "six-without-anchor",
        "anchor-last",
        "same-anchor",
        "near",
        "mention",
        "equation",
        "unknown-span-type",
    ],
)
def test_positioned_extra_results(notion, version, results):
    batch = listing(results, request_status={"type": "complete"})
    notion.add("PATCH", APPEND, ok(batch))
    with open_writer(token=TOKEN, notion_version=version) as w:
        receipt = w.append_children(PAGE_ID, children=[WANTED], after=ANCHOR)
    assert receipt == {**batch, "results": [stored(4)]}
    assert len(notion.requests) == 1
    body = notion.body(0)
    assert body["children"] == [WANTED]
    sent = body.get("after") or body["position"]["after_block"]["id"]
    assert sent == ANCHOR


@VERSIONS
def test_positioned_plain_text(notion, version):
    plain = stored(4, "Plain", bold=False, link=None)
    batch = listing([stored(3, "Earlier"), plain, stored(5, "Plain", bold=False)])
    notion.add("PATCH", APPEND, ok(batch))
    with open_writer(token=TOKEN, notion_version=version) as w:
        receipt = w.append_children(
            PAGE_ID, children=[blocks.paragraph("Plain")], after=ANCHOR
        )
    assert receipt["results"] == [plain] and len(notion.requests) == 1


@VERSIONS
def test_positioned_styles_and_color(notion, version):
    span = blocks.text(WORDS, italic=True, color="red")
    child = {"type": "paragraph", "paragraph": {"rich_text": [span], "color": "blue"}}
    styles = {**stored(4)["paragraph"]["rich_text"][0]["annotations"]}
    styles.update(bold=False, italic=True, color="red")
    found = respan(stored(4, link=None), annotations=styles)
    found["paragraph"]["color"] = "blue"
    lookalike = respan(stored(5, link=None), annotations=styles)
    batch = listing([stored(3, "Earlier"), found, lookalike, other(6)])
    notion.add("PATCH", APPEND, ok(batch))
    with open_writer(token=TOKEN, notion_version=version) as w:
        receipt = w.append_children(PAGE_ID, children=[child], after=ANCHOR)
    assert receipt["results"] == [found] and notion.body(0)["children"] == [child]


def sparse(number, *spans, parent=None):
    """A paragraph with Notion's optional fields and default styles omitted."""
    return {
        **block(number),
        "parent": parent or {"type": "page_id", "page_id": PAGE_ID},
        "type": "paragraph",
        "paragraph": {"rich_text": [*spans]},
    }


SPARSE = {"type": "text", "text": {"content": WORDS, "link": {"url": LINK}}}


@VERSIONS
@pytest.mark.parametrize("styles", [{"bold": True}, {"bold": True, "color": "default"}])
def test_positioned_sparse_defaults(notion, version, styles):
    found = sparse(4, SPARSE | {"annotations": styles})
    later = sparse(5, {"type": "text", "text": {"content": "Later"}})
    batch = listing(
        [sparse(3, {"type": "text", "text": {"content": "x"}}), found, later]
    )
    notion.add("PATCH", APPEND, ok(batch))
    with open_writer(token=TOKEN, notion_version=version) as w:
        receipt = w.append_children(PAGE_ID, children=[WANTED], after=ANCHOR)
    assert receipt == {**batch, "results": [found]} and len(notion.requests) == 1


@VERSIONS
def test_positioned_block_parent(notion, version):
    owner = block(9)["id"]
    under = {"type": "block_id", "block_id": owner}
    found = {**stored(4), "parent": under}
    batch = listing([{**stored(3, "Earlier"), "parent": under}, found, other(5)])
    batch["results"][2]["parent"] = under
    notion.add("PATCH", f"/v1/blocks/{owner}/children", ok(batch))
    with open_writer(token=TOKEN, notion_version=version) as w:
        receipt = w.append_children(owner, children=[WANTED], after=ANCHOR)
    assert receipt == {**batch, "results": [found]} and len(notion.requests) == 1


def moved(item, parent):
    return {**item, "parent": parent}


ELSEWHERE = {"type": "page_id", "page_id": page(2)["id"]}
NESTED = {"type": "block_id", "block_id": PAGE_ID}
SPLIT = {
    **stored(4),
    "paragraph": {
        "rich_text": [
            {"type": "text", "text": {"content": "Quarterly "}},
            {"type": "text", "text": {"content": "notes"}},
        ]
    },
}
INLINE = spanned(4, *stored(4)["paragraph"]["rich_text"], children=[LINE])
UID = "00000000-0000-4000-8000-0000000000d1"
COMPLETE = {"type": "complete"}


def mention(sub, value):
    """A mention span of subtype `sub` holding `value`."""
    return {
        "type": "mention",
        "mention": {"type": sub, sub: value},
        "plain_text": "x",
        "href": None,
    }


def inline(item, children):
    """`item` with inline `children` on its paragraph."""
    return {**item, "paragraph": {**item["paragraph"], "children": children}}


def status(item, **flags):
    """`item` with a complete `request_status` that also carries `flags`."""
    return {**item, "request_status": COMPLETE | flags}


@VERSIONS
@pytest.mark.parametrize(
    "batch",
    [
        listing([stored(3, "Earlier"), stored(5, "Later")]),
        listing([stored(4), stored(5)]),
        listing([stored(4), stored(4)]),
        listing([stored(4), {**stored(5, "x"), "id": ANCHOR.replace("-", "")}] * 2),
        listing([stored(4), {**stored(5, "x"), "id": block(4)["id"].upper()}]),
        listing([stored(3, "Earlier"), stored(4), stored(3, "Earlier")]),
        listing([stored(4), moved(stored(5, "Later"), ELSEWHERE)]),
        listing([stored(4), moved(stored(5, "Later"), NESTED)]),
        listing([moved(stored(4), ELSEWHERE), stored(5, "Later")]),
        listing([stored(4), moved(stored(5, "Later"), None)]),
        listing([stored(4), {**stored(5, "Later"), "id": PAGE_ID}]),
        listing([stored(3, "Earlier"), stored(5, "Later"), stored(4)]),
        listing([stored(4), stored(3, "Earlier")]),
        listing([respan(stored(4, "Other"), plain_text=WORDS), stored(5, "Later")]),
        listing([respan(stored(4), plain_text="Other"), stored(5, "Later")]),
        listing([respan(stored(4), href="https://example.org/x"), other(5)]),
        listing([stored(4, link="https://example.org/x"), other(5)]),
        listing([stored(4, bold=1), other(5)]),
        listing([stored(4), respan(stored(5), annotations=None)]),
        listing([SPLIT, other(5)]),
        listing(
            [
                {**stored(4), "paragraph": {**stored(4)["paragraph"], "color": "red"}},
                other(5),
            ]
        ),
        listing(
            [respan(stored(4), annotations={"bold": True, "color": "red"}), other(5)]
        ),
        listing([stored(4, has_children=True), other(5)]),
        listing([stored(4, in_trash=True, archived=True), other(5)]),
        listing([stored(4, archived=True), other(5)]),
        listing([stored(4), {**stored(5), "paragraph": {"rich_text": None}}]),
        listing([stored(4), {**stored(5), "paragraph": {"rich_text": [None]}}]),
        listing([stored(4), respan(stored(5), text=None)]),
        # Every neighboring paragraph is checked, not only the match.
        listing([stored(4), stored(5, bold=1)]),
        listing([stored(4), stored(5, "Later", bold=1)]),
        listing([stored(4), stored(5, "Later", bold=None)]),
        listing([stored(4), respan(stored(5, "Later"), annotations=[])]),
        listing([stored(4), respan(stored(5, "Later"), annotations={"color": 5})]),
        listing([stored(4), respan(stored(5, "Later"), annotations={"color": "x"})]),
        listing([stored(4), spanned(5, *stored(5)["paragraph"]["rich_text"], color=0)]),
        listing([stored(4), spanned(5, color="chartreuse")]),
        listing([stored(4), respan(stored(5, "Later"), text={"content": 5})]),
        listing(
            [stored(4), respan(stored(5), text={"content": "Later", "link": LINK})]
        ),
        listing(
            [stored(4), respan(stored(5), text={"content": "x", "link": {"url": 5}})]
        ),
        listing(
            [stored(4), respan(stored(5), text={"content": "x", "link": {"to": LINK}})]
        ),
        listing([stored(4), spanned(5, {"type": "mention", "plain_text": "x"})]),
        listing([stored(4), spanned(5, {**MENTION, "mention": {"type": "date"}})]),
        listing([stored(4), spanned(5, {**MENTION, "mention": None})]),
        listing([stored(4), spanned(5, {"type": "equation", "plain_text": "x"})]),
        listing([stored(4), spanned(5, {**EQUATION, "equation": {"expression": 5}})]),
        listing([stored(4), spanned(5, {"type": "future"})]),
        listing([stored(4), spanned(5, {"type": ""})]),
        listing([stored(4), respan(stored(5, WORDS + " "), plain_text=WORDS)]),
        listing([stored(4), respan(stored(5, bold=False), href="https://x.test/")]),
        listing([stored(4), respan(stored(5, "Later"), plain_text=None)]),
        listing([stored(4), spanned(5, children=None)]),
        # The matched paragraph must not carry inline children.
        listing([INLINE, other(5)]),
        listing([{**INLINE, "has_children": True}, other(5)]),
        listing([{k: v for k, v in INLINE.items() if k != "has_children"}, other(5)]),
        listing(
            [{**INLINE, "paragraph": {**INLINE["paragraph"], "children": {}}}, other(5)]
        ),
        # Explicitly partial receipts, anywhere in the receipt.
        listing([stored(4), stored(5, "Later")], partial=True),
        listing([stored(4), stored(5, "Later")], is_partial=True),
        listing([stored(4), stored(5, "Later")], incomplete=True),
        listing([stored(4), stored(5, "Later")], is_incomplete=True),
        listing([stored(4), stored(5, "Later")], partial=None),
        listing([stored(3, "Earlier", partial=True), stored(4)]),
        listing([stored(3, "Earlier"), stored(4, is_incomplete=True)]),
        listing([stored(4, is_partial=True), other(5)]),
        listing([stored(4), stored(5, "Later", incomplete=True)]),
        listing([stored(4), stored(5, "Later", incomplete_reason="max_items")]),
        listing([stored(4), page(2)]),
        listing([stored(4), stored(5, "Later", has_more=True)]),
        listing([stored(4), {**stored(5, "Later"), "id": None}]),
        listing([stored(4), {**other(5), "divider": None}]),
        listing([stored(4), stored(5, "Later")], next_cursor="more"),
        listing([stored(4), stored(5, "Later")], has_more=None),
        listing([stored(4), stored(5, "Later")], request_status={"type": "x"}),
        listing([stored(4), stored(5, "Later")], type="page"),
        listing([stored(4), None]),
        {"object": "list", "results": {"0": stored(4)}},
        # Partial or unfinished flags nested in request_status, anywhere.
        listing([stored(4), other(5)], request_status=COMPLETE | {"partial": True}),
        listing([stored(4), other(5)], request_status=COMPLETE | {"is_partial": 1}),
        listing([stored(4), other(5)], request_status=COMPLETE | {"incomplete": None}),
        listing([stored(4), other(5)], request_status=COMPLETE | {"has_more": True}),
        listing([stored(4), other(5)], request_status=COMPLETE | {"next_cursor": "c"}),
        listing([status(stored(3, "Earlier"), is_partial=True), stored(4)]),
        listing([status(stored(3, "Earlier"), next_url="u"), stored(4)]),
        listing([status(stored(4), is_incomplete=True), other(5)]),
        listing([status(stored(4), partial="no"), other(5)]),
        listing([stored(4), status(stored(5, "Later"), incomplete=True)]),
        listing([stored(4), status(other(5), has_more=None)]),
        # No paragraph in the receipt may carry inline children.
        listing([inline(stored(3, "Earlier"), [LINE]), stored(4)]),
        listing([inline(stored(3, "Earlier", has_children=True), [LINE]), stored(4)]),
        listing([stored(4), inline(stored(5, "Later"), [None])]),
        listing([stored(4), inline(stored(5, "Later"), [PARA])]),
        listing([stored(4), inline(stored(5, "Later", has_children=True), [LINE])]),
        listing([inline(stored(4), [None]), other(5)]),
        # Known mention subtypes need their identifying fields.
        listing([stored(4), spanned(5, mention("page", {"id": "page-1"}))]),
        listing([stored(4), spanned(5, mention("page", {}))]),
        listing([stored(4), spanned(5, mention("user", {"object": "user"}))]),
        listing([stored(4), spanned(5, mention("user", {"id": UID, "object": 5}))]),
        listing([stored(4), spanned(5, mention("database", {"id": 5}))]),
        listing([stored(4), spanned(5, mention("data_source", {"id": UID[:-1]}))]),
        listing([stored(4), spanned(5, mention("date", {"start": "soon"}))]),
        listing([stored(4), spanned(5, mention("date", {"start": "2026-13-01"}))]),
        listing([stored(4), spanned(5, mention("date", {"start": "20260102"}))]),
        listing([stored(4), spanned(5, mention("date", {"start": None}))]),
        listing(
            [stored(4), spanned(5, mention("date", {"start": "2026-01-02", "end": 5}))]
        ),
        listing(
            [
                stored(4),
                spanned(5, mention("date", {"start": "2026-01-02", "end": "later"})),
            ]
        ),
        listing(
            [
                stored(4),
                spanned(5, mention("date", {"start": "2026-01-02", "time_zone": 5})),
            ]
        ),
        listing([stored(4), spanned(5, mention("link_preview", {"url": None}))]),
        listing([stored(4), spanned(5, mention("link_mention", {}))]),
        listing([stored(4), spanned(5, mention("template_mention", {"type": "x"}))]),
        *(
            listing([stored(4), spanned(5, mention("template_mention", {"type": sub}))])
            for sub in ([], {}, ["template_mention_date"], 5, None)
        ),
        *(
            listing([stored(4), spanned(5, mention("date", dates))])
            for dates in (
                {"start": "2026-01-02T10:00+05:99"},
                {"start": "2026-01-02T10:00:00+05:60"},
                {"start": "2026-01-02T10:00:00.000-24:00"},
                {"start": "2026-01-02T10:00Z", "end": "2026-01-02T11:00+01:75"},
            )
        ),
        listing(
            [
                stored(4),
                spanned(
                    5,
                    mention(
                        "template_mention",
                        {"type": "template_mention_date"},
                    ),
                ),
            ]
        ),
        # A malformed mention next to an otherwise valid match.
        listing([stored(4), spanned(5, MENTION, mention("page", {"id": "x"}))]),
        # A competing neighbor with the sent text is still checked in full.
        listing(
            [
                stored(4),
                spanned(
                    5,
                    *stored(5)["paragraph"]["rich_text"],
                    mention("user", {"id": "x"}),
                ),
            ]
        ),
        listing([stored(4), inline(stored(5), [LINE])]),
    ],
)
def test_positioned_unsafe(notion, caplog, version, batch):
    caplog.set_level("DEBUG")
    notion.add("PATCH", APPEND, ok(batch))
    with (
        open_writer(token=TOKEN, notion_version=version) as w,
        pytest.raises(WriteError) as caught,
    ):
        w.append_children(PAGE_ID, children=[WANTED], after=ANCHOR)
    failure = caught.value
    assert (failure.kind, failure.outcome) == ("malformed", "unknown")
    assert failure.__context__ is failure.__cause__ is None
    for secret in (TOKEN, WORDS, LINK):
        assert secret not in f"{failure} {failure!r} {vars(failure)} {caplog.text}"
    assert len(notion.requests) == 1


def retyped(item, kind):
    return {key: value for key, value in item.items() if key != "paragraph"} | {
        "type": kind,
        kind: item["paragraph"],
    }


@VERSIONS
@pytest.mark.parametrize(
    "children,after",
    [
        ([WANTED], None),
        ([WANTED, LINE], ANCHOR),
        ([blocks.heading([blocks.text(WORDS, bold=True, link=LINK)])], ANCHOR),
        ([blocks.quote([blocks.text(WORDS, bold=True, link=LINK)])], ANCHOR),
        ([blocks.paragraph([blocks.text("Quarterly "), blocks.text("notes")])], ANCHOR),
        ([blocks.paragraph([])], ANCHOR),
        (
            [{**WANTED, "paragraph": {**WANTED["paragraph"], "children": [LINE]}}],
            ANCHOR,
        ),
    ],
    ids=["unpositioned", "two", "heading", "quote", "runs", "empty", "nested"],
)
def test_positioned_extra_results_unsupported(notion, version, children, after):
    first = retyped(stored(4), children[0]["type"])
    notion.add("PATCH", APPEND, ok(listing([first, other(5), stored(6, "Later")])))
    with (
        open_writer(token=TOKEN, notion_version=version) as w,
        pytest.raises(WriteError) as caught,
    ):
        w.append_children(PAGE_ID, children=children, after=after)
    assert (caught.value.kind, caught.value.outcome) == ("malformed", "unknown")
    assert len(notion.requests) == 1


@VERSIONS
def test_positioned_media_extra_results(notion, version):
    image = {**block(4), "parent": ONE["parent"], "type": "image", "image": HOSTED}
    notion.add("PATCH", APPEND, ok(listing([image, stored(5, "Later")])))
    with (
        open_writer(token=TOKEN, notion_version=version) as w,
        pytest.raises(WriteError) as caught,
    ):
        w.append_children(
            PAGE_ID, children=[{"type": "image", "image": UPLOAD}], after=ANCHOR
        )
    failure = caught.value
    assert (failure.kind, failure.outcome) == ("malformed", "unknown")
    assert (failure.stage, failure.upload_id) == ("attach", BLOCK_ID)
    assert len(notion.requests) == 1


@VERSIONS
def test_positioned_exact_count_unchanged(notion, version):
    # One result keeps the existing type-only check and returns the envelope.
    batch = listing([stored(4, "Different")])
    notion.add("PATCH", APPEND, ok(batch))
    with open_writer(token=TOKEN, notion_version=version) as w:
        assert w.append_children(PAGE_ID, children=[WANTED], after=ANCHOR) == batch
    assert len(notion.requests) == 1


VALID_MENTIONS = [
    mention("page", {"id": UID}),
    mention("user", {"object": "user", "id": UID}),
    mention("user", {"id": UID.replace("-", "")}),
    mention("database", {"id": UID}),
    mention("data_source", {"id": UID}),
    mention("date", {"start": "2026-01-02", "end": None, "time_zone": None}),
    mention("date", {"start": "2026-01-02", "end": "2026-01-09"}),
    mention(
        "date",
        {"start": "2026-01-02T10:00:00.000+00:00", "end": "2026-01-02T11:00:00Z"},
    ),
    mention("date", {"start": "2026-01-02T10:00:00", "time_zone": "Europe/Paris"}),
    mention(
        "date", {"start": "2026-01-02T10:00+05:30", "end": "2026-01-02T11:00-23:59"}
    ),
    mention("link_preview", {"url": "https://example.org/preview"}),
    mention("link_mention", {"href": "https://example.org/mention"}),
    mention(
        "template_mention",
        {"type": "template_mention_date", "template_mention_date": "today"},
    ),
    mention(
        "template_mention",
        {"type": "template_mention_user", "template_mention_user": "me"},
    ),
    mention("future_subtype", {"anything": 1}),
]


@VERSIONS
@pytest.mark.parametrize("span", VALID_MENTIONS)
def test_positioned_valid_mention_siblings(notion, version, span):
    batch = listing(
        [stored(3, "Earlier"), stored(4), spanned(5, span), spanned(6, MENTION, span)],
        request_status={"type": "complete", "partial": False},
    )
    notion.add("PATCH", APPEND, ok(batch))
    with open_writer(token=TOKEN, notion_version=version) as w:
        receipt = w.append_children(PAGE_ID, children=[WANTED], after=ANCHOR)
    assert receipt == {**batch, "results": [stored(4)]} and len(notion.requests) == 1


@VERSIONS
def test_positioned_sibling_children_without_inline(notion, version):
    # Neighbors may have nested children when they hold no inline content.
    anchor = inline(stored(3, "Earlier", has_children=True), [])
    later = stored(5, "Later", has_children=True)
    toggle = {**other(6, "toggle"), "has_children": True}
    settled = status(stored(4), partial=False, is_incomplete=False)
    batch = listing([anchor, settled, later, toggle])
    notion.add("PATCH", APPEND, ok(batch))
    with open_writer(token=TOKEN, notion_version=version) as w:
        receipt = w.append_children(PAGE_ID, children=[WANTED], after=ANCHOR)
    assert receipt == {**batch, "results": [settled]} and len(notion.requests) == 1


@VERSIONS
def test_positioned_entirely_sparse_plain_text(notion, version):
    # No annotations, link, derived fields, color or flags anywhere.
    found = sparse(4, {"type": "text", "text": {"content": "Plain"}})
    batch = {
        "object": "list",
        "results": [sparse(3, {"type": "text", "text": {"content": "x"}}), found],
    }
    notion.add("PATCH", APPEND, ok(batch))
    with open_writer(token=TOKEN, notion_version=version) as w:
        receipt = w.append_children(
            PAGE_ID, children=[blocks.paragraph("Plain")], after=ANCHOR
        )
    assert receipt == {**batch, "results": [found]} and len(notion.requests) == 1


@VERSIONS
@pytest.mark.parametrize(
    "result",
    [
        inline(stored(4), [LINE]),
        status(stored(4), partial=True),
        spanned(4, mention("page", {"id": "x"})),
    ],
    ids=["inline", "status", "mention"],
)
def test_positioned_exact_count_keeps_type_only_check(notion, version, result):
    # The surplus checks do not apply when one result answers one block.
    batch = listing([result])
    notion.add("PATCH", APPEND, ok(batch))
    with open_writer(token=TOKEN, notion_version=version) as w:
        assert w.append_children(PAGE_ID, children=[WANTED], after=ANCHOR) == batch
    assert len(notion.requests) == 1


def test_positioned_request_must_be_one_text_span():
    # Only a text span can identify the sent paragraph among neighbors.
    sent = {"type": "paragraph", "paragraph": {"rich_text": [MENTION]}}
    items = [stored(4), spanned(5, MENTION)]
    with pytest.raises(ReadError) as caught:
        _responses.appended(listing(items), TOKEN, PAGE_ID, [sent], ANCHOR)
    assert caught.value.kind == "malformed"
