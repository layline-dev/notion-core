"""Native content stays detached, including nested data and reference edges."""

from dataclasses import FrozenInstanceError

import pytest

from notion_core import Document, ReadError
from notion_core.document import Block, DocumentIssue
from tests.fake_notion import PAGE_ID, PROVIDER_TEXT, error, listing, ok
from tests.test_document_wire import BODY, PAGE, ROOT, children, node, queue


@pytest.mark.parametrize("reason", ["denied", "missing", "max_requests", "max_blocks"])
def test_child_gap_position(notion, make_reader, reason):
    parent = node(1, "table", True)
    child = node(2, "divider", parent=parent["id"])
    queue(notion, listing([parent, node(3, "breadcrumb")]))
    notion.add("GET", children(parent), ok(listing([child], next_cursor="more")))
    options = {}
    if reason in ("denied", "missing"):
        notion.add("GET", children(parent), error(403 if reason == "denied" else 404))
    else:
        options[reason] = 4 if reason == "max_requests" else 3
    doc = make_reader().get_document(PAGE_ID, allow_partial=True, **options)
    assert doc.issues[0] == DocumentIssue(reason, parent["id"], (0,))
    expected = ["[table]", "[divider]", f"[gap: {reason}]", "[breadcrumb]"]
    if options:
        expected.append("[gap: remainder]")
    assert doc.plain_text().splitlines() == expected


def test_retained_subtree_before_gap(notion, make_reader):
    parent = node(1, "column_list", True)
    child = node(2, "column", True, parent["id"])
    leaf = node(3, "divider", parent=child["id"])
    sibling = node(4, "breadcrumb")
    queue(notion, listing([parent, sibling]))
    notion.add(
        "GET", children(parent), ok(listing([child], next_cursor="more")), error(403)
    )
    notion.add("GET", children(child), ok(listing([leaf])))
    doc = make_reader().get_document(PAGE_ID, allow_partial=True)
    assert doc.issues == (DocumentIssue("denied", parent["id"], (0,)),)
    assert [b.raw for b in doc.walk()] == [parent, child, leaf, sibling]
    assert doc.plain_text().splitlines() == [
        "[column_list]",
        "[column]",
        "[divider]",
        "[gap: denied]",
        "[breadcrumb]",
    ]


def test_node_gap_position(notion, make_reader):
    blocks = [
        node(1, "table", True),
        node(2, "unsupported"),
        node(3, "future", True),
        node(4, "divider"),
    ]
    queue(notion, listing(blocks))
    doc = make_reader().get_document(PAGE_ID, allow_partial=True, max_depth=1)
    assert doc.plain_text().splitlines() == [
        "[table]",
        "[gap: max_depth]",
        "[unsupported]",
        "[gap: unsupported]",
        "[unknown]",
        "[gap: unknown_container]",
        "[divider]",
    ]


def test_detached_body(notion, make_reader):
    spans = [
        {
            "plain_text": "雪\n",
            "annotations": {"bold": True},
            "href": "https://x.invalid",
        },
        {"type": "mention", "mention": {"page": {"id": PAGE_ID}}, "plain_text": "@A"},
        {"type": "equation", "equation": {"expression": "x"}, "plain_text": "²"},
    ]
    asset = {"url": "https://private.invalid", "expiry_time": "2026-01-01T00:00:00Z"}
    page = ROOT | {"cover": asset, "icon": {"emoji": "🌊"}, "extra": PROVIDER_TEXT}
    blocks = [
        node(1, "toggle", True, rich_text=spans, color="red"),
        node(2, "image", file=asset, caption=spans),
        node(3, "future", strange=[asset]),
        node(4, "child_page", True),
        node(5, "child_database", True),
        node(
            6,
            "synced_block",
            True,
            synced_from={"type": "block_id", "block_id": PAGE_ID},
        ),
        node(7, "link_to_page", True, page_id=PAGE_ID),
        node(8, "file", external={"url": asset["url"]}),
        node(9, "equation", expression="π"),
    ]
    table = node(10, "table", True, blocks[0]["id"])
    row = node(11, "table_row", False, table["id"], cells=[spans, [], spans])
    notion.add("GET", PAGE, ok(page), ok(page))
    notion.add("GET", BODY, ok(listing(blocks)))
    notion.add("GET", children(blocks[0]), ok(listing([table])))
    notion.add("GET", children(table), ok(listing([row])))
    with make_reader() as reader:
        doc = reader.get_document(PAGE_ID, max_depth=3, max_requests=5, max_blocks=11)
    assert isinstance(doc, Document) and doc.is_complete
    assert [b.raw for b in doc.blocks] == blocks
    assert [b.raw for b in doc.walk()] == [blocks[0], table, row, *blocks[1:]]
    first = doc.blocks[0]
    assert isinstance(first, Block) and first.parent_id == PAGE_ID
    assert first.children[0].children[0] is doc.by_id(
        row["id"].replace("-", "").upper()
    )
    assert first.boundary is None and all(b.boundary for b in doc.blocks[3:7])
    text = "雪\n@A²"
    assert doc.plain_text() == (
        f"{text}\n[table]\n{text}\t\t{text}\n{text}\n[unknown]\n[child_page]\n"
        "[child_database]\n[synced_copy]\n[link_to_page]\n[file]\nπ"
    )
    first.raw["toggle"]["rich_text"][0].clear()
    doc.raw_page["cover"].clear()
    assert first.raw == blocks[0] and doc.raw_page == page
    with pytest.raises(FrozenInstanceError):
        first.type = "other"
    for key in (PAGE_ID, PROVIDER_TEXT):
        with pytest.raises(KeyError) as caught:
            doc.by_id(key)
        assert key not in repr(caught.value) + repr(doc) + repr(first)
    assert len(notion.requests) == 5


@pytest.mark.parametrize(
    "kind,reason", [("unsupported", "unsupported"), ("future", "unknown_container")]
)
@pytest.mark.parametrize("partial", [True, False])
def test_opaque_gap(notion, make_reader, kind, reason, partial):
    raw = node(1, kind, True, opaque=PROVIDER_TEXT)
    notion.add("GET", PAGE, ok(ROOT), ok(ROOT))
    notion.add("GET", BODY, ok(listing([raw])))
    reader = make_reader()
    if not partial:
        with pytest.raises(ReadError) as caught:
            reader.get_document(PAGE_ID)
        assert caught.value.kind == "incomplete"
        return
    doc = reader.get_document(PAGE_ID, allow_partial=True)
    assert doc.issues == (DocumentIssue(reason, raw["id"], (0,)),)
    assert doc.blocks[0].raw == raw and doc.blocks[0].boundary is None
    assert not doc.is_complete and f"[gap: {reason}]" in doc.plain_text()
    assert raw["id"] not in repr(doc.issues)
    assert PROVIDER_TEXT not in repr(doc) + repr(doc.blocks) + doc.plain_text()
    with pytest.raises(FrozenInstanceError):
        doc.issues[0].reason = "other"
