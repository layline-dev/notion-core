"""Opt-in property selection at the SDK's HTTP boundary."""

from typing import Any

import pytest

from notion_core import ReadError
from tests.conftest import MakeReader
from tests.fake_notion import (
    DATA_SOURCE_ID,
    DATABASE_ID,
    PAGE_ID,
    PROVIDER_TEXT,
    TOKEN,
    FakeNotion,
    error,
    listing,
    ok,
    page,
)

QUERY = f"/v1/data_sources/{DATA_SOURCE_ID}/query"
GET = f"/v1/pages/{PAGE_ID}"
NAME = "  Résumé + / & ?#  "
RAW = "%3aUPa"
COUNT = {"id": RAW, "type": "number", "number": 0}
REL = {"id": "rel", "type": "relation", "relation": [{"id": PAGE_ID}]}


def row(uid: str = PAGE_ID, **changes: Any) -> dict[str, Any]:
    return {
        "object": "page",
        "id": uid,
        "parent": {
            "type": "data_source_id",
            "data_source_id": DATA_SOURCE_ID.upper().replace("-", ""),
            "database_id": DATABASE_ID,
        },
        "properties": {
            NAME: {"id": "title", "type": "title", "title": []},
            "Count": COUNT,
            "Links": REL | {"has_more": False},
            "Other": {"type": "future", "partial": True},
        },
    } | changes


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_wire(make_reader: MakeReader, notion: FakeNotion, version: str) -> None:
    first, last = row(), row(page(2)["id"])
    notion.add(
        "POST",
        QUERY,
        ok(listing([first, {"object": "data_source"}], next_cursor="a")),
        ok(listing([], next_cursor="b")),
        error(503, "service_unavailable"),
        ok(listing([last])),
    )
    notion.add("GET", GET, error(503, "service_unavailable"), ok(first))
    reader = make_reader(notion_version=version, max_attempts=2)
    conditions = [
        {"property": "Project", "relation": {"contains": PAGE_ID}},
        {"property": "Status", "status": {"equals": "Open"}},
        {"property": "Dependencies", "relation": {"is_not_empty": True}},
    ]
    sorts = [{"property": "Count", "direction": "descending"}]
    wanted = (NAME, RAW, "Links")
    selectors = list(wanted)
    rows = reader.query_pages(
        DATA_SOURCE_ID,
        filter={"and": conditions.copy()},
        sorts=sorts,
        filter_properties=selectors,
    )
    selectors.clear()
    assert not notion.requests
    assert list(rows) == [first, last]
    assert reader.get_page(PAGE_ID, filter_properties=wanted) == first
    assert len(notion.requests) == 6
    params = [("filter_properties", s) for s in wanted]
    for request in notion.requests:
        assert request.headers["Notion-Version"] == version
        assert request.url.params.multi_items() == params
        assert b"%253aUPa" in request.url.query
        if request.method == "GET":
            assert not request.content
    for i, cursor in enumerate([None, "a", "b", "b"]):
        body = {"filter": {"and": conditions}, "sorts": sorts}
        assert notion.body(i) == (body | ({"start_cursor": cursor} if cursor else {}))


class Broken(list[str]):
    def __iter__(self):
        raise RuntimeError(PROVIDER_TEXT)


@pytest.mark.parametrize(
    "bad",
    [
        "Count",
        b"Count",
        [],
        {},
        {"Count"},
        iter(["Count"]),
        [None],
        [1],
        [" "],
        ["a", "a"],
        [str(i) for i in range(101)],
        ["x\ud800"],
        ["x\n"],
        ["a\x85"],
        ["x%00"],
        [TOKEN],
        ["%6e" + TOKEN[1:]],
        Broken(),
    ],
)
def test_invalid_is_eager(
    make_reader: MakeReader, notion: FakeNotion, bad: Any
) -> None:
    reader = make_reader()
    for method, uid in [
        (reader.query_pages, DATA_SOURCE_ID),
        (reader.get_page, PAGE_ID),
    ]:
        with pytest.raises(ReadError) as exc:
            method(uid, filter_properties=bad)
        assert exc.value.kind == "invalid"
        assert exc.value.__context__ is None
        assert TOKEN not in str(exc.value) and PROVIDER_TEXT not in str(exc.value)
    assert not notion.requests


def test_max_and_raw_values(make_reader: MakeReader, notion: FakeNotion) -> None:
    props: dict[str, Any] = {
        str(i): {"id": str(i), "type": "future", "future": None} for i in range(100)
    }
    props["0"] = {"id": "0", "type": "checkbox", "checkbox": False}
    body = row(PAGE_ID.upper().replace("-", ""), properties=props)
    notion.add("GET", GET, ok(body))
    assert make_reader().get_page(PAGE_ID, filter_properties=list(props)) == body


@pytest.mark.parametrize(
    "selectors,props",
    [
        (["missing"], {}),
        ([":UPa"], {"Count": COUNT}),
        (["Count", RAW], {"Count": COUNT}),
        ([RAW], {"Count": COUNT, RAW: REL | {"has_more": False}}),
        ([RAW], {"Count": COUNT, "Other": COUNT}),
        (["Count", "Other"], {"Count": COUNT, "Other": COUNT}),
        (["Count"], {"Count": None}),
    ],
)
def test_resolution(
    make_reader: MakeReader,
    notion: FakeNotion,
    selectors: list[str],
    props: dict[str, Any],
) -> None:
    notion.add("GET", GET, ok(row(properties=props)))
    with pytest.raises(ReadError) as exc:
        make_reader().get_page(PAGE_ID, filter_properties=selectors)
    assert exc.value.kind == "malformed"


@pytest.mark.parametrize("extra_first", [False, True])
@pytest.mark.parametrize("query", [False, True])
def test_extra_shares_selected_id(
    make_reader: MakeReader, notion: FakeNotion, extra_first: bool, query: bool
) -> None:
    extra = {"Other": {"id": RAW}}
    selected = {"Count": COUNT}
    item = row(properties=extra | selected if extra_first else selected | extra)
    reader = make_reader()
    if query:
        notion.add("POST", QUERY, ok(listing([item])))
    else:
        notion.add("GET", GET, ok(item))
    with pytest.raises(ReadError) as exc:
        if query:
            next(reader.query_pages(DATA_SOURCE_ID, filter_properties=["Count"]))
        else:
            reader.get_page(PAGE_ID, filter_properties=["Count"])
    assert exc.value.kind == "malformed"
    assert len(notion.requests) == 1


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize(
    "changed",
    [COUNT | {"id": "%3AUPa"}, {"id": RAW, "type": "checkbox", "checkbox": False}],
)
def test_selector_drift(
    make_reader: MakeReader, notion: FakeNotion, split: bool, changed: dict[str, Any]
) -> None:
    bad = row(page(2)["id"], properties={"Count": changed})
    if split:
        notion.add("POST", QUERY, ok(listing([row()], next_cursor="a")))
    notion.add("POST", QUERY, ok(listing([bad] if split else [row(), bad])))
    rows = make_reader().query_pages(DATA_SOURCE_ID, filter_properties=["Count"])
    if split:
        assert next(rows) == row()
    with pytest.raises(ReadError) as exc:
        next(rows)
    assert exc.value.kind == "malformed"
    assert len(notion.requests) == (2 if split else 1)


def test_id_survives_rename(make_reader: MakeReader, notion: FakeNotion) -> None:
    renamed = row(page(2)["id"], properties={"Total": COUNT, "Extra": {"id": "%3AUPa"}})
    notion.add("POST", QUERY, ok(listing([row(), renamed])))
    rows = make_reader().query_pages(DATA_SOURCE_ID, filter_properties=[RAW])
    assert list(rows) == [row(), renamed]
    assert len(notion.requests) == 1


@pytest.mark.parametrize(
    "prop",
    [
        COUNT | {"id": " "},
        COUNT | {"type": []},
        COUNT | {"type": "id"},
        COUNT | {"type": "date"},
        COUNT | {"type": "status", "status": {"partial": True}},
        COUNT | {"type": "people", "people": [{"incomplete": True}]},
        COUNT | {"type": "is_incomplete", "is_incomplete": False},
        COUNT | {"partial": True},
        COUNT | {"has_more": 0},
        COUNT | {"next_url": PROVIDER_TEXT},
        REL,
        REL | {"has_more": True},
        REL | {"has_more": False, "relation": [{"id": "bad"}]},
        {"id": "t", "type": "rich_text", "rich_text": [{}] * 25},
        {"id": "r", "type": "rollup", "rollup": {"type": "incomplete"}},
        {"id": "r", "type": "rollup", "rollup": {"type": "array", "array": [REL]}},
    ],
)
@pytest.mark.parametrize("query", [False, True])
def test_no_partial_batch(
    make_reader: MakeReader, notion: FakeNotion, prop: dict[str, Any], query: bool
) -> None:
    reader = make_reader()
    if query:
        bad = row(page(2)["id"], properties={"Count": prop})
        notion.add("POST", QUERY, ok(listing([row(), bad], next_cursor="more")))
    else:
        notion.add("GET", GET, ok(row(properties={"Count": prop})))
    with pytest.raises(ReadError) as exc:
        if query:
            next(reader.query_pages(DATA_SOURCE_ID, filter_properties=["Count"]))
        else:
            reader.get_page(PAGE_ID, filter_properties=["Count"])
    assert exc.value.kind == "malformed"
    assert PROVIDER_TEXT not in str(exc.value)
    assert len(notion.requests) == 1


@pytest.mark.parametrize(
    "bad",
    [
        row("invalid"),
        row(PAGE_ID.upper().replace("-", "")),
        row(
            page(2)["id"], parent={"type": "data_source_id", "data_source_id": PAGE_ID}
        ),
        row(page(2)["id"], next_cursor="unexpected"),
        row(page(2)["id"], is_partial=True),
    ],
)
def test_late_invalid_page(
    make_reader: MakeReader, notion: FakeNotion, bad: dict[str, Any]
) -> None:
    notion.add(
        "POST",
        QUERY,
        ok(listing([row()], next_cursor="a")),
        ok(listing([bad], next_cursor="b")),
    )
    rows = make_reader().query_pages(DATA_SOURCE_ID, filter_properties=[RAW])
    assert next(rows) == row()
    with pytest.raises(ReadError) as exc:
        next(rows)
    assert exc.value.kind == "malformed"


@pytest.mark.parametrize(
    "extra",
    [
        {"page_id": PAGE_ID},
        {"block_id": PAGE_ID},
        {"workspace": True},
        {"database_id": "bad"},
        {"database_id": None},
    ],
)
def test_intermediate_parent(
    make_reader: MakeReader, notion: FakeNotion, extra: dict[str, Any]
) -> None:
    first = row()
    del first["parent"]["database_id"]
    bad = row(page(3)["id"])
    bad["parent"].update(extra)
    notion.add(
        "POST",
        QUERY,
        ok(listing([first], next_cursor="a")),
        ok(listing([row(page(2)["id"]), bad], next_cursor="b")),
    )
    rows = make_reader().query_pages(DATA_SOURCE_ID, filter_properties=[RAW])
    assert next(rows) == first
    with pytest.raises(ReadError) as exc:
        next(rows)
    assert exc.value.kind == "malformed"
    assert len(notion.requests) == 2


@pytest.mark.parametrize("scope", ["batch", "page", "property"])
def test_late_incomplete(
    make_reader: MakeReader, notion: FakeNotion, scope: str
) -> None:
    item = row(page(2)["id"])
    batch = listing([item], next_cursor="more")
    target = {"batch": batch, "page": item, "property": item["properties"][NAME]}[scope]
    target["request_status"] = {
        "type": "incomplete",
        "incomplete_reason": "query_limit",
    }
    notion.add("POST", QUERY, ok(listing([row()], next_cursor="a")), ok(batch))
    rows = make_reader().query_pages(DATA_SOURCE_ID, filter_properties=[NAME])
    assert next(rows) == row()
    with pytest.raises(ReadError) as exc:
        next(rows)
    assert exc.value.kind == "incomplete"


@pytest.mark.parametrize(
    "extra",
    [
        {"partial": True},
        {"incomplete_reason": "limit"},
        {"next_url": PROVIDER_TEXT},
        {"next_cursor": " "},
    ],
)
def test_intermediate_metadata(
    make_reader: MakeReader, notion: FakeNotion, extra: dict[str, Any]
) -> None:
    notion.add("POST", QUERY, ok(listing([row()], next_cursor="a") | extra))
    with pytest.raises(ReadError) as exc:
        next(make_reader().query_pages(DATA_SOURCE_ID, filter_properties=[NAME]))
    assert exc.value.kind == "malformed"


def test_late_truncated_relation(make_reader: MakeReader, notion: FakeNotion) -> None:
    bad = row(page(3)["id"], properties={"Links": REL | {"has_more": True}})
    notion.add(
        "POST",
        QUERY,
        ok(listing([row()], next_cursor="a")),
        ok(listing([row(page(2)["id"]), bad])),
    )
    rows = make_reader().query_pages(DATA_SOURCE_ID, filter_properties=["Links"])
    assert next(rows) == row()
    with pytest.raises(ReadError) as exc:
        next(rows)
    assert exc.value.kind == "malformed"
    assert len(notion.requests) == 2


def test_identity_and_close(make_reader: MakeReader, notion: FakeNotion) -> None:
    notion.add("GET", GET, ok(row(page(2)["id"])))
    notion.add("POST", QUERY, ok(listing([row(), row(page(2)["id"])])))
    with make_reader() as reader:
        with pytest.raises(ReadError) as exc:
            reader.get_page(PAGE_ID, filter_properties=[RAW])
        assert exc.value.kind == "malformed"
        rows = reader.query_pages(DATA_SOURCE_ID, filter_properties=[NAME])
        assert next(rows) == row()
    with pytest.raises(ReadError) as exc:
        next(rows)
    assert exc.value.kind == "closed"


def test_none_is_unchanged(make_reader: MakeReader, notion: FakeNotion) -> None:
    notion.add("GET", GET, ok(page()))
    notion.add("POST", QUERY, ok(listing([page(), page()])))
    reader = make_reader()
    assert reader.get_page(PAGE_ID, filter_properties=None) == page()
    assert list(reader.query_pages(DATA_SOURCE_ID, filter_properties=None)) == [
        page(),
        page(),
    ]
    assert all(not request.url.query for request in notion.requests)
