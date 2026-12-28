"""Every list response is checked in full before anything in it is yielded."""

import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest

from notion_core import Reader, ReadError
from tests.conftest import MakeReader
from tests.fake_notion import (
    BLOCK_ID,
    DATA_SOURCE_ID,
    DATABASE_ID,
    PAGE_ID,
    TOKEN,
    FakeNotion,
    block,
    listing,
    ok,
    page,
)


@dataclass(frozen=True)
class Endpoint:
    method: str
    path: str
    read: Callable[[Reader], Iterator[dict[str, Any]]]
    item: Callable[[int], dict[str, Any]]
    accepted: frozenset[str]


def property_item(number: int) -> dict[str, Any]:
    return {"object": "property_item", "type": "relation", "relation": {"id": number}}


ENDPOINTS = {
    "query": Endpoint(
        "POST",
        f"/v1/data_sources/{DATA_SOURCE_ID}/query",
        lambda reader: reader.query_pages(DATA_SOURCE_ID),
        page,
        frozenset({"page", "data_source"}),
    ),
    "children": Endpoint(
        "GET",
        f"/v1/blocks/{BLOCK_ID}/children",
        lambda reader: reader.iter_block_children(BLOCK_ID),
        block,
        frozenset({"block"}),
    ),
    "property": Endpoint(
        "GET",
        f"/v1/pages/{PAGE_ID}/properties/title",
        lambda reader: reader.iter_property_items(PAGE_ID, "title"),
        property_item,
        frozenset({"property_item"}),
    ),
}

# The full matrix of malformed answers goes through this endpoint; every
# endpoint shares the same checks, and gets its own smaller set of cases.
CHILDREN = ENDPOINTS["children"]


def drain(iterator: Iterator[dict[str, Any]]) -> tuple[list[Any], ReadError | None]:
    yielded: list[Any] = []
    try:
        for item in iterator:
            yielded.append(item)
    except ReadError as err:
        return yielded, err
    return yielded, None


def without(body: dict[str, Any], key: str) -> dict[str, Any]:
    return {k: v for k, v in body.items() if k != key}


def with_(body: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {**body, **changes}


# Each takes a valid final batch holding one item and breaks it.
Breaker = Callable[[dict[str, Any]], Any]

MALFORMED: dict[str, Breaker] = {
    "json-array": lambda body: [body],
    "json-string": lambda body: "list",
    "json-null": lambda body: None,
    "no-object": lambda body: without(body, "object"),
    "object-not-list": lambda body: with_(body, object="page"),
    "no-results": lambda body: without(body, "results"),
    "results-not-a-list": lambda body: with_(body, results={"0": body["results"][0]}),
    "no-has-more": lambda body: without(body, "has_more"),
    "has-more-string": lambda body: with_(body, has_more="false"),
    "has-more-int": lambda body: with_(body, has_more=0),
    "item-not-a-mapping": lambda body: with_(body, results=[*body["results"], "x"]),
    "item-without-object": lambda body: with_(body, results=[*body["results"], {}]),
    "item-object-not-text": lambda body: with_(
        body, results=[*body["results"], {"object": 5}]
    ),
    "request-status-null": lambda body: with_(body, request_status=None),
    "request-status-text": lambda body: with_(body, request_status="complete"),
    "request-status-empty": lambda body: with_(body, request_status={}),
    "request-status-unknown": lambda body: with_(
        body, request_status={"type": "partial"}
    ),
    "complete-with-reason": lambda body: with_(
        body,
        request_status={"type": "complete", "incomplete_reason": "query_result_limit"},
    ),
    "more-without-cursor": lambda body: with_(body, has_more=True, next_cursor=None),
    "more-cursor-absent": lambda body: without(
        with_(body, has_more=True), "next_cursor"
    ),
    "more-empty-cursor": lambda body: with_(body, has_more=True, next_cursor=""),
    "more-cursor-not-text": lambda body: with_(body, has_more=True, next_cursor=5),
    "end-with-cursor": lambda body: with_(body, has_more=False, next_cursor="c9"),
    "end-with-empty-cursor": lambda body: with_(body, has_more=False, next_cursor=""),
}

INCOMPLETE: dict[str, Breaker] = {
    "incomplete": lambda body: with_(
        body,
        request_status={
            "type": "incomplete",
            "incomplete_reason": "query_result_limit_reached",
        },
    ),
    "incomplete-without-reason": lambda body: with_(
        body, request_status={"type": "incomplete"}
    ),
}

ACCEPTED: dict[str, Breaker] = {
    "plain": lambda body: body,
    "request-status-complete": lambda body: with_(
        body, request_status={"type": "complete"}
    ),
    "complete-null-reason": lambda body: with_(
        body, request_status={"type": "complete", "incomplete_reason": None}
    ),
    "end-cursor-absent": lambda body: (
        body if body["has_more"] else without(body, "next_cursor")
    ),
    "extra-fields": lambda body: with_(body, type="page_or_data_source", page={}),
}

BAD = [(name, "malformed", b) for name, b in MALFORMED.items()] + [
    (name, "incomplete", b) for name, b in INCOMPLETE.items()
]


@pytest.mark.parametrize(("name", "kind", "breaker"), BAD, ids=[b[0] for b in BAD])
@pytest.mark.parametrize("late", [False, True], ids=["first", "late"])
def test_a_bad_batch_yields_nothing_from_that_batch(
    make_reader: MakeReader,
    notion: FakeNotion,
    name: str,
    kind: str,
    breaker: Breaker,
    late: bool,
) -> None:
    good = [ok(listing([block(1)], next_cursor="c1"))] if late else []
    notion.add("GET", CHILDREN.path, *good, ok(breaker(listing([block(2)]))))
    yielded, err = drain(CHILDREN.read(make_reader(max_attempts=3)))
    assert yielded == ([block(1)] if late else [])
    assert err is not None
    assert (err.kind, err.status, err.code) == (kind, None, None)
    assert len(notion.requests) == len(good) + 1


@pytest.mark.parametrize("breaker", ACCEPTED.values(), ids=ACCEPTED.keys())
def test_valid_batches_are_accepted_first_and_late(
    make_reader: MakeReader, notion: FakeNotion, breaker: Breaker
) -> None:
    notion.add(
        "GET",
        CHILDREN.path,
        ok(breaker(listing([block(1)], next_cursor="c1"))),
        ok(breaker(listing([block(2)]))),
    )
    assert list(CHILDREN.read(make_reader())) == [block(1), block(2)]


@pytest.mark.parametrize("endpoint", ENDPOINTS.values(), ids=ENDPOINTS.keys())
@pytest.mark.parametrize(
    ("breaker", "kind"),
    [(MALFORMED["no-has-more"], "malformed"), (INCOMPLETE["incomplete"], "incomplete")],
    ids=["malformed", "incomplete"],
)
@pytest.mark.parametrize("late", [False, True], ids=["first", "late"])
def test_every_endpoint_checks_first_and_late_batches(
    make_reader: MakeReader,
    notion: FakeNotion,
    endpoint: Endpoint,
    breaker: Breaker,
    kind: str,
    late: bool,
) -> None:
    good = [ok(listing([endpoint.item(1)], next_cursor="c1"))] if late else []
    bad = ok(breaker(listing([endpoint.item(2)])))
    notion.add(endpoint.method, endpoint.path, *good, bad)
    yielded, err = drain(endpoint.read(make_reader(max_attempts=3)))
    assert yielded == ([endpoint.item(1)] if late else [])
    assert err is not None
    assert err.kind == kind
    assert len(notion.requests) == len(good) + 1


OBJECT_TYPES = ["", "error", "list", "database", "data_source", "page", "block"]
WRONG_TYPES = [
    (name, wrong)
    for name, endpoint in ENDPOINTS.items()
    for wrong in [*OBJECT_TYPES, "property_item"]
    if wrong not in endpoint.accepted
]


@pytest.mark.parametrize(
    ("name", "wrong"), WRONG_TYPES, ids=[f"{n}-{w or 'empty'}" for n, w in WRONG_TYPES]
)
def test_an_item_of_the_wrong_type_is_malformed_before_its_batch(
    make_reader: MakeReader, notion: FakeNotion, name: str, wrong: str
) -> None:
    endpoint = ENDPOINTS[name]
    other = {"object": wrong, "id": PAGE_ID}
    notion.add(endpoint.method, endpoint.path, ok(listing([endpoint.item(1), other])))
    yielded, err = drain(endpoint.read(make_reader(max_attempts=3)))
    assert yielded == []
    assert err is not None
    assert err.kind == "malformed"
    assert len(notion.requests) == 1


# `object` values that are not strings, after a valid item. Lists and dicts
# cannot be hashed, so they must never reach a set lookup.
BAD_OBJECT_FIELDS: dict[str, dict[str, Any]] = {
    "array": {"object": []},
    "dict": {"object": {}},
    "null": {"object": None},
    "absent": {"id": PAGE_ID},
}
BAD_OBJECT_CASES = [
    (endpoint, field) for endpoint in ENDPOINTS for field in BAD_OBJECT_FIELDS
]


@pytest.mark.parametrize(
    ("name", "field"),
    BAD_OBJECT_CASES,
    ids=[f"{n}-{f}" for n, f in BAD_OBJECT_CASES],
)
def test_an_item_whose_object_is_not_text_is_malformed_before_its_batch(
    make_reader: MakeReader, notion: FakeNotion, name: str, field: str
) -> None:
    endpoint = ENDPOINTS[name]
    other = BAD_OBJECT_FIELDS[field]
    notion.add(endpoint.method, endpoint.path, ok(listing([endpoint.item(1), other])))
    yielded, err = drain(endpoint.read(make_reader(max_attempts=3)))
    assert yielded == []
    assert err is not None
    assert err.kind == "malformed"
    assert len(notion.requests) == 1


def test_a_repeated_cursor_is_malformed(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    notion.add(
        "GET",
        CHILDREN.path,
        ok(listing([block(1)], next_cursor="c1")),
        ok(listing([block(2)], next_cursor="c2")),
        ok(listing([block(3)], next_cursor="c1")),
    )
    yielded, err = drain(CHILDREN.read(make_reader()))
    assert yielded == [block(1), block(2)]
    assert err is not None
    assert err.kind == "malformed"
    assert len(notion.requests) == 3


def test_a_cursor_pointing_at_itself_is_malformed(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    notion.add(
        "GET",
        CHILDREN.path,
        ok(listing([block(1)], next_cursor="c1")),
        ok(listing([block(2)], next_cursor="c1")),
    )
    yielded, err = drain(CHILDREN.read(make_reader()))
    assert yielded == [block(1)]
    assert err is not None
    assert err.kind == "malformed"


def test_cursors_are_tracked_per_traversal(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    notion.add(
        "GET",
        CHILDREN.path,
        ok(listing([block(1)], next_cursor="c1")),
        ok(listing([block(2)])),
        ok(listing([block(1)], next_cursor="c1")),
        ok(listing([block(2)])),
    )
    reader = make_reader()
    assert len(list(CHILDREN.read(reader))) == 2
    assert len(list(CHILDREN.read(reader))) == 2


# The token in a cursor, as given or percent-encoded. One decoding pass (as a
# server may make) turns each encoded form back into the token.
TOKEN_CURSORS = {
    "equal": TOKEN,
    "suffix": f"abc{TOKEN}",
    "prefix": f"{TOKEN}==",
    "encoded-upper": TOKEN.replace("_", "%5F"),
    "encoded-lower": TOKEN.replace("_", "%5f"),
    "encoded-inside": "prefix" + TOKEN.replace("_", "%5F") + "suffix",
}


@pytest.mark.parametrize("cursor", TOKEN_CURSORS.values(), ids=TOKEN_CURSORS.keys())
def test_a_cursor_carrying_the_token_is_malformed_and_never_sent(
    make_reader: MakeReader,
    notion: FakeNotion,
    caplog: pytest.LogCaptureFixture,
    cursor: str,
) -> None:
    # The cursor goes into the next request and so into httpx's request log.
    caplog.set_level(logging.INFO, logger="httpx")
    notion.add("GET", CHILDREN.path, ok(listing([block(1)], next_cursor=cursor)))
    yielded, err = drain(CHILDREN.read(make_reader(max_attempts=3)))
    assert yielded == []
    assert err is not None
    assert err.kind == "malformed"
    assert TOKEN not in str(err)
    assert cursor not in str(err)
    assert len(notion.requests) == 1
    assert TOKEN not in caplog.text
    assert cursor not in caplog.text


def test_a_cursor_with_percent_escapes_is_followed_unchanged(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    # Decoding is only for the token check: the cursor sent in the query
    # body is the one received, escapes included. (Query-string cursors:
    # test_wire.test_cursors_are_sent_exactly_as_received.)
    endpoint = ENDPOINTS["query"]
    cursor = "abc%5Fdef%2F%25%3D"
    notion.add(
        endpoint.method,
        endpoint.path,
        ok(listing([page(1)], next_cursor=cursor)),
        ok(listing([page(2)])),
    )
    assert list(endpoint.read(make_reader())) == [page(1), page(2)]
    assert notion.body(1)["start_cursor"] == cursor


@pytest.mark.parametrize("cursor", ["\ud800", "abc\udfffdef"], ids=["lone", "inner"])
def test_an_unencodable_cursor_is_malformed_before_its_batch(
    make_reader: MakeReader, notion: FakeNotion, cursor: str
) -> None:
    # It would fail to encode in the next request, after its batch was yielded.
    notion.add("GET", CHILDREN.path, ok(listing([block(1)], next_cursor=cursor)))
    yielded, err = drain(CHILDREN.read(make_reader(max_attempts=3)))
    assert yielded == []
    assert err is not None
    assert err.kind == "malformed"
    assert len(notion.requests) == 1


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize(
    ("name", "location"),
    [
        ("query", "list"),
        ("query", "item"),
        ("property", "list"),
        ("property", "descriptor"),
        ("property", "item"),
    ],
)
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("next_url", "https://next.invalid/opaque"),
        ("next_url", ""),
        ("next_url", False),
        ("next_url", 0),
        ("incomplete_reason", "limit"),
        ("next_cursor", "extra"),
        ("has_more", True),
        ("partial", True),
        ("is_partial", True),
        ("request_status", {"type": "complete", "incomplete_reason": "limit"}),
        ("request_status", {"type": "incomplete"}),
    ],
)
def test_terminal_conflict_rejects_whole_batch(
    make_reader: MakeReader,
    notion: FakeNotion,
    name: str,
    location: str,
    field: str,
    value: Any,
    late: bool,
) -> None:
    endpoint = ENDPOINTS[name]
    good = [ok(listing([endpoint.item(1)], next_cursor="c1"))] if late else []
    last = endpoint.item(3)
    batch = listing([endpoint.item(2), last])
    descriptor = {"type": "relation", "relation": {}}
    if name == "property":
        batch.update(type="property_item", property_item=descriptor)
    target = {"list": batch, "descriptor": descriptor, "item": last}[location]
    target[field] = value
    notion.add(endpoint.method, endpoint.path, *good, ok(batch))
    yielded, err = drain(endpoint.read(make_reader(max_attempts=3)))
    assert yielded == ([endpoint.item(1)] if late else [])
    assert err is not None
    expected = "incomplete" if value == {"type": "incomplete"} else "malformed"
    assert err.kind == expected
    assert len(notion.requests) == len(good) + 1


@pytest.mark.parametrize("name", sorted(ENDPOINTS))
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("request_status", {"type": "incomplete"}),
        ("request_status", {"type": "complete", "incomplete_reason": "limit"}),
        ("has_more", True),
        ("next_cursor", "extra"),
        ("partial", True),
        ("is_partial", True),
        ("next_url", "https://next.invalid/opaque"),
        ("next_url", ""),
        ("next_url", False),
        ("incomplete_reason", "limit"),
        ("partial", 0),
    ],
)
def test_an_unfinished_item_rejects_an_intermediate_batch(
    make_reader: MakeReader, notion: FakeNotion, name: str, field: str, value: Any
) -> None:
    # Each item describes only itself: it must be finished on every page,
    # not only the last, while the list itself still has more to come.
    endpoint = ENDPOINTS[name]
    item = endpoint.item(2) | {field: value}
    first = listing([endpoint.item(1), item], next_cursor="c1")
    notion.add(endpoint.method, endpoint.path, ok(first))
    yielded, err = drain(endpoint.read(make_reader(max_attempts=3)))
    assert yielded == [] and err is not None
    expected = "incomplete" if value == {"type": "incomplete"} else "malformed"
    assert err.kind == expected
    assert len(notion.requests) == 1


def test_a_final_list_is_checked_before_its_items(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    # Both are wrong; the list's own metadata decides the error kind.
    item = page(1) | {"request_status": {"type": "incomplete"}}
    final = listing([item], partial=True)
    notion.add(ENDPOINTS["query"].method, ENDPOINTS["query"].path, ok(final))
    _, err = drain(ENDPOINTS["query"].read(make_reader()))
    assert err is not None and err.kind == "malformed"


def test_a_final_descriptor_is_checked_before_its_items(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    endpoint = ENDPOINTS["property"]
    final = listing([property_item(1) | {"partial": True}])
    final.update(
        type="property_item",
        property_item={"type": "relation", "request_status": {"type": "incomplete"}},
    )
    notion.add(endpoint.method, endpoint.path, ok(final))
    _, err = drain(endpoint.read(make_reader()))
    assert err is not None and err.kind == "incomplete"


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
@pytest.mark.parametrize("name", ["query", "property"])
@pytest.mark.parametrize("omit_cursor", [False, True])
def test_terminal_controls(
    make_reader: MakeReader,
    notion: FakeNotion,
    version: str,
    name: str,
    omit_cursor: bool,
) -> None:
    endpoint = ENDPOINTS[name]
    cursor = "opaque%2F+="
    first = listing([], next_cursor=cursor)
    item = endpoint.item(1)
    final = listing([item], next_url=None, incomplete_reason=None, partial=False)
    if omit_cursor:
        del final["next_cursor"]
    if name == "property":
        first["property_item"] = {
            "type": "rollup",
            "rollup": {"type": "incomplete", "incomplete": {}},
            "next_url": "https://next.invalid/opaque",
        }
        final["property_item"] = {
            "type": "rollup",
            "rollup": {"type": "number", "number": 1},
            "next_url": None,
            "request_status": {"type": "complete"},
        }
    notion.add(endpoint.method, endpoint.path, ok(first), ok(final))
    assert list(endpoint.read(make_reader(notion_version=version))) == [item]
    assert len(notion.requests) == 2
    assert all(r.headers["Notion-Version"] == version for r in notion.requests)
    params = notion.body(1) if name == "query" else notion.requests[1].url.params
    assert params["start_cursor"] == cursor


def test_a_late_property_item_is_malformed(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    endpoint = ENDPOINTS["property"]
    notion.add(
        "GET",
        endpoint.path,
        ok(listing([property_item(1)], next_cursor="c1")),
        ok(property_item(2)),
    )
    yielded, err = drain(endpoint.read(make_reader()))
    assert yielded == [property_item(1)]
    assert err is not None
    assert err.kind == "malformed"


SINGLE: dict[str, tuple[str, Callable[[Reader], Any]]] = {
    "database": (
        f"/v1/databases/{DATABASE_ID}",
        lambda reader: reader.get_database(DATABASE_ID),
    ),
    "data_source": (
        f"/v1/data_sources/{DATA_SOURCE_ID}",
        lambda reader: reader.get_data_source(DATA_SOURCE_ID),
    ),
    "page": (f"/v1/pages/{PAGE_ID}", lambda reader: reader.get_page(PAGE_ID)),
}


@pytest.mark.parametrize(
    "body",
    [
        [],
        "page",
        None,
        {},
        {"object": "list", "results": []},
        {"object": "error"},
        {"object": 1},
    ],
    ids=["array", "string", "null", "empty", "list", "error", "object-not-text"],
)
def test_a_single_object_must_be_an_object_of_its_type(
    make_reader: MakeReader, notion: FakeNotion, body: Any
) -> None:
    notion.add("GET", f"/v1/pages/{PAGE_ID}", ok(body))
    with pytest.raises(ReadError) as caught:
        make_reader(max_attempts=3).get_page(PAGE_ID)
    assert caught.value.kind == "malformed"
    assert len(notion.requests) == 1


@pytest.mark.parametrize("expected", SINGLE.keys())
@pytest.mark.parametrize("other", SINGLE.keys())
def test_single_object_reads_reject_other_object_types(
    make_reader: MakeReader, notion: FakeNotion, expected: str, other: str
) -> None:
    path, read = SINGLE[expected]
    notion.add("GET", path, ok({"object": other, "id": PAGE_ID}))
    if other == expected:
        assert read(make_reader()) == {"object": other, "id": PAGE_ID}
        return
    with pytest.raises(ReadError) as caught:
        read(make_reader())
    assert caught.value.kind == "malformed"


# Single-object answers, including the single property item Notion returns
# for a non-list property, check request_status as lists do.
SINGLE_ANSWERS: dict[str, tuple[str, Callable[[Reader], Any]]] = {
    **SINGLE,
    "property_item": (
        ENDPOINTS["property"].path,
        lambda reader: list(reader.iter_property_items(PAGE_ID, "title")),
    ),
}

SINGLE_STATUSES = [
    ({"type": "incomplete"}, "incomplete"),
    (
        {"type": "incomplete", "incomplete_reason": "query_result_limit_reached"},
        "incomplete",
    ),
    ("complete", "malformed"),
    (None, "malformed"),
    ({"type": "partial"}, "malformed"),
    ({"type": "complete", "incomplete_reason": "x"}, "malformed"),
]


@pytest.mark.parametrize(("status", "kind"), SINGLE_STATUSES)
def test_a_single_object_answer_checks_request_status(
    make_reader: MakeReader, notion: FakeNotion, status: Any, kind: str
) -> None:
    notion.add(
        "GET", f"/v1/pages/{PAGE_ID}", ok({"object": "page", "request_status": status})
    )
    with pytest.raises(ReadError) as caught:
        make_reader(max_attempts=3).get_page(PAGE_ID)
    assert caught.value.kind == kind
    assert len(notion.requests) == 1


@pytest.mark.parametrize("name", SINGLE_ANSWERS.keys())
def test_every_single_object_answer_checks_request_status(
    make_reader: MakeReader, notion: FakeNotion, name: str
) -> None:
    path, read = SINGLE_ANSWERS[name]
    complete = {"object": name, "request_status": {"type": "complete"}}
    incomplete = {"object": name, "request_status": {"type": "incomplete"}}
    notion.add("GET", path, ok(complete), ok(incomplete))
    reader = make_reader()
    assert read(reader) == ([complete] if name == "property_item" else complete)
    with pytest.raises(ReadError) as caught:
        read(reader)
    assert caught.value.kind == "incomplete"
