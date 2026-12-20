"""Inventory is paged, not implicitly expanded or reconciled."""

import inspect
import socket

import pytest

from notion_core import Reader, ReadError
from tests.fake_notion import DATA_SOURCE_ID as SOURCE
from tests.fake_notion import DATABASE_ID as DB
from tests.fake_notion import PAGE_ID as VIEW
from tests.fake_notion import TOKEN, error, listing, ok
from tests.test_wire import assert_notion_request

TEMPLATES = f"/v1/data_sources/{SOURCE}/templates"
VIEWS = "/v1/views"
ITEM = {"object": "view", "id": VIEW}
DETAIL = ITEM | {"parent": {"type": "database_id", "database_id": DB}, "type": "table"}
TEMPLATE = {"id": VIEW, "name": "Blank", "is_default": False}


def templates(items, cursor=None):
    return {"templates": items, "has_more": cursor is not None, "next_cursor": cursor}


def views(items, cursor=None):
    return listing(items, type="view", view={}, next_cursor=cursor)


def test_guard_installed(no_network):
    for fn in (
        socket.getaddrinfo,
        socket.create_connection,
        socket.socket.connect,
        socket.socket.connect_ex,
    ):
        assert fn.__module__ == "tests.conftest"
    assert not no_network


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
@pytest.mark.parametrize(
    "method,uid,path,envelope,item,query",
    [
        ("iter_templates", SOURCE, TEMPLATES, templates, TEMPLATE, {}),
        ("iter_views", DB, VIEWS, views, ITEM, {"database_id": DB}),
    ],
)
def test_inventory(
    make_reader, notion, version, method, uid, path, envelope, item, query
):
    reader = make_reader(notion_version=version)
    notion.add("GET", path, ok(envelope([], "a+b")), ok(envelope([item])))
    inventory = getattr(reader, method)(uid)
    assert not notion.requests
    assert list(inventory) == [item]
    first, last = notion.requests
    for request in notion.requests:
        assert_notion_request(request, "GET", path, version=version)
        assert not request.content
    assert dict(first.url.params) == query
    assert dict(last.url.params) == query | {"start_cursor": "a+b"}


@pytest.mark.parametrize(
    "method,uid,path,envelope,item",
    [
        ("iter_templates", SOURCE, TEMPLATES, templates, TEMPLATE),
        ("iter_views", DB, VIEWS, views, ITEM),
    ],
)
@pytest.mark.parametrize("kind", ["malformed", "incomplete", "limited"])
def test_late_failure(make_reader, notion, method, uid, path, envelope, item, kind):
    late = {
        "malformed": ok(envelope([item], "loop")),
        "incomplete": ok(envelope([]) | {"request_status": {"type": "incomplete"}}),
        "limited": error(429, "rate_limited"),
    }
    notion.add("GET", path, ok(envelope([item], "loop")), late[kind])
    iterator = getattr(make_reader(), method)(uid)
    assert next(iterator) == item
    with pytest.raises(ReadError) as exc:
        next(iterator)
    assert exc.value.kind == kind and len(notion.requests) == 2


@pytest.mark.parametrize(
    "body",
    [
        listing([]),
        templates([TEMPLATE, {}]),
        templates([TEMPLATE | {"is_default": 1}]),
        templates([TEMPLATE | {"name": None}]),
        templates([TEMPLATE | {"id": SOURCE}]),
        templates([], TOKEN),
        templates([], " "),
        templates(None),
        templates([]) | {"has_more": 1},
    ],
)
def test_bad_templates(make_reader, notion, body):
    notion.add("GET", TEMPLATES, ok(body))
    with pytest.raises(ReadError) as exc:
        next(make_reader().iter_templates(SOURCE))
    assert exc.value.kind == "malformed"


@pytest.mark.parametrize(
    "body",
    [
        listing([ITEM]),
        views([ITEM, {}]),
        views([ITEM | {"id": DB}]),
        views([ITEM | {"id": "bad"}]),
        views([ITEM | {"parent": {"type": "database_id", "database_id": SOURCE}}]),
        views([]) | {"type": "page"},
        views([]) | {"view": []},
        views([], TOKEN),
    ],
)
def test_bad_views(make_reader, notion, body):
    notion.add("GET", VIEWS, ok(body))
    with pytest.raises(ReadError) as exc:
        next(make_reader().iter_views(DB))
    assert exc.value.kind == "malformed"


@pytest.mark.parametrize(
    "method,identifier",
    [
        (Reader.iter_templates, "data_source_id"),
        (Reader.iter_views, "database_id"),
        (Reader.get_view, "view_id"),
    ],
)
def test_read_signatures(method, identifier):
    params = inspect.signature(method).parameters
    assert list(params) == ["self", identifier]
    for param in params.values():
        assert param.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        assert param.default is inspect.Parameter.empty


@pytest.mark.parametrize(
    "method,uid,path,body",
    [
        ("iter_templates", SOURCE, TEMPLATES, templates([TEMPLATE])),
        ("iter_views", DB, VIEWS, views([ITEM])),
    ],
)
def test_missing_terminal_cursor(make_reader, notion, method, uid, path, body):
    terminal = body.copy()
    del terminal["next_cursor"]
    notion.add("GET", path, ok(terminal))
    with pytest.raises(ReadError) as exc:
        next(getattr(make_reader(), method)(uid))
    assert exc.value.kind == "malformed"


@pytest.mark.parametrize(
    "extra,kind",
    [
        ({"request_status": {"type": "incomplete"}}, "incomplete"),
        ({"has_more": True}, "malformed"),
    ],
)
def test_invalid_second_reference_before_yield(make_reader, notion, extra, kind):
    second = ITEM | {"id": SOURCE} | extra
    notion.add("GET", VIEWS, ok(views([ITEM, second])))
    with pytest.raises(ReadError) as exc:
        next(make_reader().iter_views(DB))
    assert exc.value.kind == kind


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"type": "dashboard", "data_source_id": None, "name": "Summary"},
        {"name": "All", "data_source_id": SOURCE},
    ],
)
def test_view_read(make_reader, notion, extra, version):
    path = f"{VIEWS}/{VIEW}"
    body = DETAIL | extra
    notion.add("GET", path, error(503), ok(body))
    reader = make_reader(max_attempts=2, notion_version=version)
    assert reader.get_view(VIEW) == body
    assert len(notion.requests) == 2
    for request in notion.requests:
        assert_notion_request(request, "GET", path, version=version)


@pytest.mark.parametrize(
    "extra",
    [
        {"id": SOURCE},
        {"parent": None},
        {"type": []},
        {"has_more": True},
        {"data_source_id": None},
        {"data_source_id": VIEW},
        {"data_source_id": DB},
        {"data_source_id": "bad"},
        {"name": 3},
        {"parent": {"type": "database_id", "database_id": VIEW}},
    ],
)
def test_bad_view(make_reader, notion, extra):
    notion.add("GET", f"{VIEWS}/{VIEW}", ok(DETAIL | extra))
    with pytest.raises(ReadError) as exc:
        make_reader().get_view(VIEW)
    assert exc.value.kind == "malformed"


@pytest.mark.parametrize(
    "body",
    [
        templates([TEMPLATE | {"data_source_id": DB}]),
        templates([TEMPLATE | {"object": "database"}]),
        templates([]) | {"data_source_id": DB},
        templates([]) | {"next_url": "ignored"},
    ],
)
def test_conflicting_template_scope(make_reader, notion, body):
    notion.add("GET", TEMPLATES, ok(body))
    with pytest.raises(ReadError) as exc:
        list(make_reader().iter_templates(SOURCE))
    assert exc.value.kind == "malformed"


@pytest.mark.parametrize(
    "body",
    [
        views([ITEM | {"database_id": SOURCE}]),
        views([]) | {"database_id": SOURCE},
        views([ITEM | {"view_id": SOURCE}]),
        views([DETAIL | {"type": "dashboard", "data_source_id": SOURCE}]),
    ],
)
def test_conflicting_view_scope(make_reader, notion, body):
    notion.add("GET", VIEWS, ok(body))
    with pytest.raises(ReadError) as exc:
        list(make_reader().iter_views(DB))
    assert exc.value.kind == "malformed"


def test_unsafe_ids(make_reader, notion):
    r = make_reader(token=VIEW)
    for method in (r.get_view, r.iter_views, r.iter_templates):
        with pytest.raises(ReadError) as exc:
            method(VIEW)
        assert exc.value.kind == "invalid"
    assert not notion.requests
    notion.add("GET", VIEWS, ok(views([ITEM])))
    with pytest.raises(ReadError) as exc:
        next(r.iter_views(DB))
    assert exc.value.kind == "malformed"
