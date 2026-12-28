"""Positioned appends: receipts that list neighboring blocks, through the real SDK."""

import pytest

from notion_core import ReadError, _block_receipts, blocks
from notion_core.writes import WriteError, open_writer
from tests.fake_notion import (
    BLOCK_ID,
    PAGE_ID,
    TOKEN,
    block,
    listing,
    ok,
    page,
)

pytestmark = pytest.mark.usefixtures("make_reader")
PARENT = {"page_id": PAGE_ID}
PARA = {"object": "block", "type": "paragraph", "paragraph": {"rich_text": []}}
LINE = {"object": "block", "type": "divider", "divider": {}}
ONE = {**PARA, "id": BLOCK_ID, "parent": {"type": "page_id", **PARENT}}
APPEND = f"/v1/blocks/{PAGE_ID}/children"
UPLOAD = {"type": "file_upload", "file_upload": {"id": BLOCK_ID}}
HOSTED = {"type": "file", "file": {"url": "https://example.invalid/file?sig=a"}}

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
        _block_receipts.appended(listing(items), TOKEN, PAGE_ID, [sent], ANCHOR)
    assert caught.value.kind == "malformed"
