"""What goes over the wire, checked at the HTTP boundary for every endpoint."""

import logging
from enum import Enum
from typing import Any

import httpx
import pytest

from notion_core import ReadError
from tests.conftest import MakeReader
from tests.fake_notion import (
    BLOCK_ID,
    DATA_SOURCE_ID,
    DATABASE_ID,
    PAGE_ID,
    PROVIDER_TEXT,
    TOKEN,
    FakeNotion,
    block,
    error,
    listing,
    ok,
    page,
)


def assert_notion_request(
    request: httpx.Request, method: str, raw_path: str, *, version: str = "2025-09-03"
) -> None:
    assert request.method == method
    assert request.url.scheme == "https"
    assert request.url.host == "api.notion.com"
    assert request.url.port is None
    assert request.url.raw_path.split(b"?", 1)[0] == raw_path.encode()
    assert request.headers["Notion-Version"] == version
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"


def test_get_database(make_reader: MakeReader, notion: FakeNotion) -> None:
    body = {"object": "database", "id": DATABASE_ID, "data_sources": []}
    notion.add("GET", f"/v1/databases/{DATABASE_ID}", ok(body))
    assert make_reader().get_database(DATABASE_ID) == body
    (request,) = notion.requests
    assert_notion_request(request, "GET", f"/v1/databases/{DATABASE_ID}")
    assert request.url.query == b""
    assert request.content == b""


def test_get_data_source(make_reader: MakeReader, notion: FakeNotion) -> None:
    body = {"object": "data_source", "id": DATA_SOURCE_ID, "properties": {}}
    notion.add("GET", f"/v1/data_sources/{DATA_SOURCE_ID}", ok(body))
    assert make_reader().get_data_source(DATA_SOURCE_ID) == body
    (request,) = notion.requests
    assert_notion_request(request, "GET", f"/v1/data_sources/{DATA_SOURCE_ID}")


def test_get_page(make_reader: MakeReader, notion: FakeNotion) -> None:
    body = {"object": "page", "id": PAGE_ID, "properties": {"Name": {"id": "title"}}}
    notion.add("GET", f"/v1/pages/{PAGE_ID}", ok(body))
    assert make_reader().get_page(PAGE_ID) == body
    (request,) = notion.requests
    assert_notion_request(request, "GET", f"/v1/pages/{PAGE_ID}")
    assert request.url.query == b""


def test_notion_version_is_sent_as_configured(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    notion.add("GET", f"/v1/pages/{PAGE_ID}", ok(page()))
    make_reader(notion_version="2022-06-28").get_page(PAGE_ID)
    assert_notion_request(
        notion.requests[0], "GET", f"/v1/pages/{PAGE_ID}", version="2022-06-28"
    )


def test_query_pages_forwards_filter_and_sorts_and_follows_cursors(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    path = f"/v1/data_sources/{DATA_SOURCE_ID}/query"
    notion.add(
        "POST",
        path,
        ok(listing([page(1), page(2)], next_cursor="cursor-a")),
        ok(listing([page(3)])),
    )
    status_filter = {"property": "Status", "status": {"equals": "Done"}}
    sorts = [{"property": "Name", "direction": "ascending"}]
    results = list(
        make_reader().query_pages(DATA_SOURCE_ID, filter=status_filter, sorts=sorts)
    )
    assert results == [page(1), page(2), page(3)]
    first, second = notion.requests
    assert_notion_request(first, "POST", path)
    assert_notion_request(second, "POST", path)
    assert first.url.query == b""
    assert first.headers["Content-Type"] == "application/json"
    assert notion.body(0) == {"filter": status_filter, "sorts": sorts}
    assert notion.body(1) == {
        "filter": status_filter,
        "sorts": sorts,
        "start_cursor": "cursor-a",
    }


def test_query_pages_without_filter_or_sorts_sends_an_empty_body(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    notion.add("POST", f"/v1/data_sources/{DATA_SOURCE_ID}/query", ok(listing([])))
    assert list(make_reader().query_pages(DATA_SOURCE_ID)) == []
    assert notion.body(0) == {}


def test_query_pages_sends_the_query_as_it_was_when_called(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    # The filter and sorts are copied when query_pages is called. Changing
    # the caller's objects afterwards, even between pages, must not change
    # what is sent with the cursor of the original query.
    path = f"/v1/data_sources/{DATA_SOURCE_ID}/query"
    notion.add(
        "POST",
        path,
        ok(listing([page(1)], next_cursor="cursor-a")),
        ok(listing([page(2)])),
    )
    condition = {"equals": "Done"}
    status_filter: dict[str, Any] = {
        "and": [{"property": "Status", "status": condition}]
    }
    direction = {"property": "Name", "direction": "ascending"}
    sorts = [direction]
    pages = make_reader().query_pages(DATA_SOURCE_ID, filter=status_filter, sorts=sorts)
    condition["equals"] = "Draft"
    assert next(pages) == page(1)
    status_filter["and"].append({"property": "Other", "checkbox": {"equals": True}})
    direction["direction"] = "descending"
    sorts.append({"property": "Extra", "direction": "ascending"})
    assert next(pages) == page(2)
    expected_filter = {"and": [{"property": "Status", "status": {"equals": "Done"}}]}
    expected_sorts = [{"property": "Name", "direction": "ascending"}]
    assert notion.body(0) == {"filter": expected_filter, "sorts": expected_sorts}
    assert notion.body(1) == {
        "filter": expected_filter,
        "sorts": expected_sorts,
        "start_cursor": "cursor-a",
    }


def test_query_pages_sends_plain_json_values_unchanged(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    notion.add("POST", f"/v1/data_sources/{DATA_SOURCE_ID}/query", ok(listing([])))
    number_filter = {
        "or": (
            {"property": "Score", "number": {"greater_than": 2, "less_than": 9.5}},
            {"property": "Done", "checkbox": {"equals": True}},
            {"property": "Note", "rich_text": {"is_empty": True}, "extra": None},
        )
    }
    list(make_reader().query_pages(DATA_SOURCE_ID, filter=number_filter))
    assert notion.body(0) == {
        "filter": {
            "or": [
                {"property": "Score", "number": {"greater_than": 2, "less_than": 9.5}},
                {"property": "Done", "checkbox": {"equals": True}},
                {"property": "Note", "rich_text": {"is_empty": True}, "extra": None},
            ]
        }
    }


def test_query_pages_sends_unicode_as_utf8(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    notion.add("POST", f"/v1/data_sources/{DATA_SOURCE_ID}/query", ok(listing([])))
    title_filter = {"property": "Name", "title": {"equals": "Caf\u00e9 \U0001f600"}}
    list(make_reader().query_pages(DATA_SOURCE_ID, filter=title_filter, sorts=()))
    assert notion.body(0) == {"filter": title_filter, "sorts": []}
    assert "Caf\u00e9 \U0001f600".encode() in notion.requests[0].content


# Deliberately (str, Enum), not StrEnum: str() of a StrEnum member is already
# its value, so it would not show a query sending "Status.DONE".


class Status(str, Enum):  # noqa: UP042
    DONE = "Done"


class Field(str, Enum):  # noqa: UP042
    STATUS = "status"
    NAME = "Name"


def test_string_enums_are_sent_as_their_values(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    notion.add("POST", f"/v1/data_sources/{DATA_SOURCE_ID}/query", ok(listing([])))
    status_filter = {"property": "Status", Field.STATUS: {"equals": Status.DONE}}
    sorts = [{"property": Field.NAME, "direction": "ascending"}]
    list(make_reader().query_pages(DATA_SOURCE_ID, filter=status_filter, sorts=sorts))
    assert notion.body(0) == {
        "filter": {"property": "Status", "status": {"equals": "Done"}},
        "sorts": [{"property": "Name", "direction": "ascending"}],
    }
    assert b"Status.DONE" not in notion.requests[0].content


def test_query_pages_yields_pages_only(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    other = {"object": "data_source", "id": DATA_SOURCE_ID}
    notion.add(
        "POST",
        f"/v1/data_sources/{DATA_SOURCE_ID}/query",
        ok(listing([page(1), other, page(2)])),
    )
    assert list(make_reader().query_pages(DATA_SOURCE_ID)) == [page(1), page(2)]


def test_iter_block_children_sends_page_size_and_cursor(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    path = f"/v1/blocks/{BLOCK_ID}/children"
    notion.add(
        "GET",
        path,
        ok(listing([block(1)], next_cursor="cursor-b")),
        ok(listing([block(2)])),
    )
    children = list(make_reader().iter_block_children(BLOCK_ID, page_size=7))
    assert children == [block(1), block(2)]
    first, second = notion.requests
    assert_notion_request(first, "GET", path)
    assert dict(first.url.params) == {"page_size": "7"}
    assert dict(second.url.params) == {"page_size": "7", "start_cursor": "cursor-b"}
    assert first.content == b""


def test_iter_block_children_defaults_to_100(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    notion.add("GET", f"/v1/blocks/{BLOCK_ID}/children", ok(listing([])))
    assert list(make_reader().iter_block_children(BLOCK_ID)) == []
    assert dict(notion.requests[0].url.params) == {"page_size": "100"}


def test_cursors_are_sent_exactly_as_received(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    cursor = "a b&c=d/e?f#g%2F"
    notion.add(
        "GET",
        f"/v1/blocks/{BLOCK_ID}/children",
        ok(listing([block(1)], next_cursor=cursor)),
        ok(listing([])),
    )
    list(make_reader().iter_block_children(BLOCK_ID))
    second = notion.requests[1]
    assert second.url.params["start_cursor"] == cursor
    assert (
        second.url.raw_path.split(b"?")[0] == f"/v1/blocks/{BLOCK_ID}/children".encode()
    )


@pytest.mark.parametrize(
    "property_id",
    [
        "title",
        "%3AUPa",
        ":UPa",
        "a%5Bxq",
        "%25",
        "Ab~_-.9",
        "x@y=z",
        "%2F",
        "%2f",
        "a%3Fb",
        "%23",
        "%5C",
        "%20",
        "%0A",
        "%2E%3F",
        # Double-encoded: one decoding pass gives "%2E%2E", not "..", and
        # the ID is sent as given.
        "%252E%252E",
        "a.b",
    ],
)
def test_property_ids_reach_the_wire_unchanged(
    make_reader: MakeReader, notion: FakeNotion, property_id: str
) -> None:
    # Notion returns property IDs already percent-encoded. They must be sent
    # exactly as given: not encoded again, and not decoded into characters
    # that would add a path segment or start a query.
    path = f"/v1/pages/{PAGE_ID}/properties/{property_id}"
    notion.add("GET", path, ok({"object": "property_item", "type": "number"}))
    list(make_reader().iter_property_items(PAGE_ID, property_id))
    (request,) = notion.requests
    assert_notion_request(request, "GET", path)
    assert request.url.raw_path == path.encode()


def test_iter_property_items_follows_cursors(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    path = f"/v1/pages/{PAGE_ID}/properties/%3AUPa"
    item_a = {"object": "property_item", "type": "relation", "relation": {"id": "a"}}
    item_b = {"object": "property_item", "type": "relation", "relation": {"id": "b"}}
    extra: dict[str, Any] = {"type": "property_item", "property_item": {"id": "x"}}
    notion.add(
        "GET",
        path,
        ok(listing([item_a], next_cursor="cursor-p", **extra)),
        ok(listing([item_b], **extra)),
    )
    items = list(make_reader().iter_property_items(PAGE_ID, "%3AUPa"))
    assert items == [item_a, item_b]
    assert dict(notion.requests[0].url.params) == {}
    assert dict(notion.requests[1].url.params) == {"start_cursor": "cursor-p"}


def test_iter_property_items_yields_a_single_property_item(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    item = {"object": "property_item", "type": "number", "number": 3}
    notion.add("GET", f"/v1/pages/{PAGE_ID}/properties/abc", ok(item))
    assert list(make_reader().iter_property_items(PAGE_ID, "abc")) == [item]
    assert len(notion.requests) == 1


def test_timeout_is_applied_to_every_phase(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    notion.add("GET", f"/v1/pages/{PAGE_ID}", ok(page()), ok(page()))
    make_reader().get_page(PAGE_ID)
    make_reader(timeout_seconds=2.5).get_page(PAGE_ID)
    default, short = (r.extensions["timeout"] for r in notion.requests)
    assert default == {"connect": 30.0, "read": 30.0, "write": 30.0, "pool": 30.0}
    assert short == {"connect": 2.5, "read": 2.5, "write": 2.5, "pool": 2.5}


def test_redirects_are_not_followed(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    redirect = httpx.Response(
        302, headers={"Location": "https://elsewhere.invalid/v1/pages/x"}
    )
    notion.add("GET", f"/v1/pages/{PAGE_ID}", redirect)
    with pytest.raises(ReadError) as caught:
        make_reader().get_page(PAGE_ID)
    assert caught.value.kind == "fatal"
    assert caught.value.status == 302
    assert len(notion.requests) == 1


def test_one_sdk_client_drives_the_httpx_client_the_reader_built(
    make_reader: MakeReader,
) -> None:
    reader = make_reader()
    assert reader._sdk.client is reader._http
    assert reader._http.follow_redirects is False
    assert str(reader._http.base_url) == "https://api.notion.com/v1/"


def test_environment_proxy_and_certificate_settings_are_ignored(
    make_reader: MakeReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The token must not be routed through a proxy named only by the
    # environment the reader happens to run in.
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    reader = make_reader()
    assert reader._http.trust_env is False


def test_trust_env_is_passed_to_the_http_client_when_asked_for(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    notion.add("GET", f"/v1/pages/{PAGE_ID}", ok(page()))
    reader = make_reader(trust_env=True)
    assert reader._http.trust_env is True
    assert reader.get_page(PAGE_ID) == page()


def test_sdk_logs_go_nowhere(
    make_reader: MakeReader, notion: FakeNotion, caplog: pytest.LogCaptureFixture
) -> None:
    # The SDK logs request URLs, Notion's error messages and response bodies.
    # It gets a logger of its own that is not part of the logging tree.
    caplog.set_level(logging.DEBUG)
    notion.add("GET", f"/v1/pages/{PAGE_ID}", error(400, "validation_error"))
    reader = make_reader()
    with pytest.raises(ReadError):
        reader.get_page(PAGE_ID)
    assert not [r for r in caplog.records if r.name.startswith("notion_client")]
    assert not [r for r in caplog.records if r.name == "notion_core.sdk"]
    assert PROVIDER_TEXT not in caplog.text
    assert TOKEN not in caplog.text
