"""Single-attempt provisioning, through the installed SDK and fake HTTP."""

from typing import Any

import httpx
import pytest

from notion_core.writes import WriteError, open_writer
from tests.fake_notion import BLOCK_ID as ANCHOR
from tests.fake_notion import DATA_SOURCE_ID as SOURCE
from tests.fake_notion import DATABASE_ID as DB
from tests.fake_notion import PAGE_ID as PAGE
from tests.fake_notion import TOKEN, error, ok
from tests.test_wire import assert_notion_request

VIEW = "3" * 32
OTHER = "4" * 32
INITIAL = {
    "properties": {
        "Name": {"title": {}},
        "Link": {
            "relation": {
                "data_source_id": OTHER,
                "type": "single_property",
                "single_property": {},
            }
        },
    }
}
PARENT = {"type": "page_id", "page_id": PAGE}
DATABASE = {
    "object": "database",
    "id": DB,
    "parent": PARENT,
    "data_sources": [{"id": SOURCE, "name": "Items"}],
}
DETAIL = {
    "object": "view",
    "id": VIEW,
    "type": "board",
    "name": "Open",
    "parent": {"type": "database_id", "database_id": DB},
    "data_source_id": SOURCE,
}
PROP = "A%2Fb"
STATUS = {"type": "status", "property_id": PROP, "group_by": "option"}
GROUP = STATUS | {"sort": {"type": "manual"}}
BOARD = {
    "name": "Open",
    "type": "board",
    "filter": {"and": [{"property": PROP, "status": {"equals": "Open"}}]},
    "sorts": [{"property": PROP, "direction": "ascending"}],
    "configuration": {
        "type": "board",
        "properties": [{"property_id": PROP, "visible": False}],
        "group_by": GROUP | {"hide_empty_groups": False},
    },
}


TABLE = {
    "name": "Related",
    "type": "table",
    "filter": {"property": PROP, "relation": {"contains": PAGE}},
}
LINK: dict[str, Any] = {
    "parent_page_id": PAGE,
    "data_source_id": SOURCE,
    "raw_view": TABLE,
}


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
@pytest.mark.parametrize("anchor", [None, ANCHOR])
def test_linked_wire(make_reader, notion, version, anchor):
    receipt = DETAIL | {
        "type": "table",
        "data_source_id": SOURCE.replace("-", "").upper(),
    }
    notion.add("POST", "/v1/views", ok(receipt))
    placement = {"parent": PARENT}
    args = LINK.copy()
    if anchor:
        placement["position"] = {"type": "after_block", "block_id": anchor}
        args["after_block_id"] = anchor
    with open_writer(token=TOKEN, notion_version=version) as w:
        assert w.create_linked_view(**args) == receipt
    (request,) = notion.requests
    assert_notion_request(request, "POST", "/v1/views", version=version)
    assert notion.body(0) == TABLE | {
        "data_source_id": SOURCE,
        "create_database": placement,
    }


@pytest.mark.parametrize(
    "override",
    [
        {"parent_page_id": "bad"},
        {"data_source_id": "bad"},
        {"after_block_id": ""},
        {"data_source_id": PAGE.upper().replace("-", "")},
        {"after_block_id": PAGE.upper().replace("-", "")},
        {"after_block_id": SOURCE.upper().replace("-", "")},
        {"raw_view": TABLE | {"configuration": {"type": "timeline"}}},
        {"raw_view": TABLE | {"filter": {"and": []}}},
        *[
            {"raw_view": TABLE | {key: OTHER}}
            for key in (
                "database_id",
                "view_id",
                "data_source_id",
                "create_database",
                "parent",
                "position",
                "after_block_id",
            )
        ],
    ],
)
def test_linked_preflight(writer, notion, override):
    with pytest.raises(WriteError) as exc:
        writer.create_linked_view(**(LINK | override))
    assert (exc.value.kind, exc.value.outcome) == ("invalid", "not_sent")
    assert not notion.requests


@pytest.mark.parametrize("flags", [{}, {"partial": False}, {"is_partial": False}])
def test_linked_complete_receipt(writer, notion, flags):
    receipt = DETAIL | {"type": "table"} | flags
    notion.add("POST", "/v1/views", ok(receipt))
    assert writer.create_linked_view(**LINK) == receipt
    assert len(notion.requests) == 1


@pytest.mark.parametrize("flag", ["partial", "is_partial"])
@pytest.mark.parametrize("value", [True, None, 0, "false"])
def test_linked_partial_receipt(writer, notion, flag, value):
    notion.add("POST", "/v1/views", ok(DETAIL | {"type": "table", flag: value}))
    with pytest.raises(WriteError) as exc:
        writer.create_linked_view(**LINK)
    assert (exc.value.kind, exc.value.outcome) == ("malformed", "unknown")
    assert len(notion.requests) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"type": "timeline"},
        {"id": "bad"},
        {"parent": None, "database_id": DB},
        {"data_source_id": OTHER},
        {"id": DB.upper().replace("-", "")},
        *[{"id": uid.upper().replace("-", "")} for uid in (PAGE, SOURCE, ANCHOR)],
        *[
            {"parent": DETAIL["parent"] | {"database_id": uid.upper().replace("-", "")}}
            for uid in (PAGE, SOURCE, ANCHOR)
        ],
    ],
)
def test_linked_bad_receipt(writer, notion, changes):
    notion.add("POST", "/v1/views", ok(DETAIL | {"type": "table"} | changes))
    with pytest.raises(WriteError) as exc:
        writer.create_linked_view(**LINK, after_block_id=ANCHOR)
    assert exc.value.outcome == "unknown" and len(notion.requests) == 1


@pytest.mark.parametrize(
    "reply",
    [
        ok({k: v for k, v in DETAIL.items() if k != "data_source_id"}),
        error(503),
        httpx.ReadTimeout(TOKEN),
    ],
)
def test_linked_uncertain(writer, notion, reply):
    notion.add("POST", "/v1/views", reply)
    with pytest.raises(WriteError) as exc:
        writer.create_linked_view(
            parent_page_id=PAGE, data_source_id=SOURCE, raw_view=BOARD
        )
    assert exc.value.outcome == "unknown" and len(notion.requests) == 1


@pytest.fixture
def writer(make_reader):
    with open_writer(token=TOKEN, min_interval_seconds=1) as w:
        yield w


def database(w, initial=INITIAL, title="Items"):
    return w.create_database(
        parent_page_id=PAGE, title=title, initial_data_source=initial
    )


def test_typed_database_properties(writer, notion):
    initial = {
        "properties": {
            "Name": {"title": {}},
            "Quantity": {"number": {"format": "number"}},
            "Priority": {"select": {"options": [{"name": "Low"}, {"name": "High"}]}},
            "Rate": {"number": {"format": "percent"}},
            "Category": {"select": {"options": [{"name": "A", "color": "blue"}]}},
        }
    }
    notion.add("POST", "/v1/databases", ok(DATABASE))
    assert database(writer, initial) == DATABASE
    assert len(notion.requests) == 1
    assert notion.body(0)["initial_data_source"] == initial


def view(w, raw=BOARD, source=SOURCE):
    return w.create_view(database_id=DB, data_source_id=source, raw_view=raw)


@pytest.mark.parametrize(
    "properties",
    [
        {1: {"title": {}}},
        {1.5: {"title": {}}},
        {False: {"title": {}}},
        {None: {"title": {}}},
        {1: {"number": {}}, "1": {"title": {}}},
        {"Name": {"title": {1: True}}},
    ],
)
def test_invalid_initial_keys(writer, notion, properties):
    notion.add("POST", "/v1/databases", ok(DATABASE))
    with pytest.raises(WriteError) as exc:
        database(writer, {"properties": properties})
    assert (exc.value.kind, exc.value.outcome) == ("invalid", "not_sent")
    assert not notion.requests


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_dual_relation(make_reader, notion, version):
    relation = {"data_source_id": OTHER, "type": "dual_property", "dual_property": {}}
    properties = {"Name": {"title": {}}, "Link": {"relation": relation}}
    notion.add("POST", "/v1/databases", ok(DATABASE))
    with open_writer(token=TOKEN, notion_version=version) as w:
        assert database(w, {"properties": properties}) == DATABASE
    (request,) = notion.requests
    assert_notion_request(request, "POST", "/v1/databases", version=version)
    assert notion.body(0)["initial_data_source"] == {"properties": properties}


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_wire(make_reader, notion, version):
    notion.add("POST", "/v1/databases", ok(DATABASE))
    notion.add("POST", "/v1/views", ok(DETAIL))
    notion.add("PATCH", f"/v1/views/{VIEW}", ok(DETAIL))
    with open_writer(token=TOKEN, notion_version=version) as w:
        assert database(w) == DATABASE
        assert view(w) == DETAIL
        assert w.update_view(VIEW, raw_changes={"sorts": []}) == DETAIL
    create, board, update = notion.requests
    assert_notion_request(create, "POST", "/v1/databases", version=version)
    assert_notion_request(board, "POST", "/v1/views", version=version)
    assert_notion_request(update, "PATCH", f"/v1/views/{VIEW}", version=version)
    assert notion.body(0) == {
        "parent": PARENT,
        "initial_data_source": INITIAL,
        "title": [{"type": "text", "text": {"content": "Items"}}],
        "is_inline": False,
    }
    assert notion.body(1) == BOARD | {"database_id": DB, "data_source_id": SOURCE}
    assert notion.body(2) == {"sorts": []}


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
@pytest.mark.parametrize("method", ["POST", "PATCH"])
@pytest.mark.parametrize(
    "config",
    [
        pytest.param({"type": "board"}, id="missing-group"),
        pytest.param({"type": "timeline"}, id="missing-date"),
        pytest.param(
            {"type": "timeline", "date_property_id": PROP, "group_by": GROUP},
            id="timeline-group",
        ),
        pytest.param({"type": "board", "group_by": STATUS}, id="missing-sort"),
        pytest.param(
            {"type": "board", "group_by": STATUS | {"sort": "manual"}}, id="string-sort"
        ),
        {"type": "table", "group_by": STATUS | {"sort": {}}},
        {"type": "table", "group_by": STATUS | {"sort": {"type": "other"}}},
        {"type": "table", "group_by": STATUS | {"sort": {"type": "manual", "x": 1}}},
        pytest.param(
            {
                "type": "table",
                "properties": [
                    {"property_id": PROP, "visible": True},
                    {"property_id": "A%2fb", "visible": False},
                ],
            },
            id="duplicate-column",
        ),
    ],
)
def test_reject_configuration(make_reader, notion, version, method, config):
    path = "/v1/views" if method == "POST" else f"/v1/views/{VIEW}"
    notion.add(method, path, ok(DETAIL | {"type": config["type"]}))
    changes = {"configuration": config}
    with (
        open_writer(token=TOKEN, notion_version=version) as w,
        pytest.raises(WriteError) as exc,
    ):
        if method == "POST":
            view(w, changes | {"type": config["type"], "name": "Open"})
        else:
            w.update_view(VIEW, raw_changes=changes)
    assert (exc.value.kind, exc.value.outcome) == ("invalid", "not_sent")
    assert not notion.requests


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
@pytest.mark.parametrize("order", ["ascending", "descending"])
def test_grouped_table_patch(make_reader, notion, version, order):
    config = {
        "type": "table",
        "group_by": STATUS | {"sort": {"type": order}},
        "properties": [
            {"property_id": key, "visible": True}
            for key in (PROP, "A%252Fb", "%FE", "%FF")
        ],
    }
    table = DETAIL | {"type": "table"}
    notion.add("PATCH", f"/v1/views/{VIEW}", ok(table), ok(table))
    with open_writer(token=TOKEN, notion_version=version) as w:
        w.update_view(VIEW, raw_changes={"configuration": config})
        w.update_view(VIEW, raw_changes={"name": "New"})
    assert notion.body(0) == {"configuration": config}
    assert notion.body(1) == {"name": "New"}


@pytest.mark.parametrize("layout", ["table", "timeline"])
def test_configuration(writer, notion, layout):
    config = {"type": layout}
    if layout == "timeline":
        config["date_property_id"] = PROP
    raw = {"type": layout, "name": "Dates", "configuration": config}
    notion.add("POST", "/v1/views", ok(DETAIL | {"type": layout}))
    view(writer, raw)
    assert notion.body(0)["configuration"] == config


@pytest.mark.parametrize(
    "changes",
    [
        {"id": None},
        {"id": PAGE},
        {"parent": None},
        {"parent": PARENT | {"page_id": OTHER}},
        {"parent": PARENT | {"database_id": DB}},
        {"data_sources": None},
        {"data_sources": []},
        {"data_sources": [{}]},
        {"data_sources": [{"id": DB.replace("-", ""), "name": "A"}]},
        {"data_sources": DATABASE["data_sources"] + [{"id": OTHER, "name": "B"}]},
    ],
)
def test_bad_database_receipt(writer, notion, changes):
    notion.add("POST", "/v1/databases", ok(DATABASE | changes))
    with pytest.raises(WriteError) as exc:
        database(writer)
    assert (exc.value.kind, exc.value.outcome) == ("malformed", "unknown")
    assert len(notion.requests) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"id": DB},
        {"id": SOURCE},
        {"parent": {}},
        {"parent": {"type": "database_id", "database_id": OTHER}},
        {"type": "table"},
        {"data_source_id": OTHER},
        {"data_source_id": None},
        {"has_more": True},
        {"object": "page"},
        {"type": "dashboard"},
        {"database_id": OTHER},
    ],
)
def test_bad_view_receipt(writer, notion, changes):
    notion.add("POST", "/v1/views", ok(DETAIL | changes))
    with pytest.raises(WriteError) as exc:
        view(writer)
    assert exc.value.outcome == "unknown"


def test_partial_view(writer, notion):
    partial = {k: v for k, v in DETAIL.items() if k not in ("name", "data_source_id")}
    notion.add("POST", "/v1/views", ok(partial))
    notion.add(
        "PATCH",
        f"/v1/views/{VIEW}",
        ok(partial),
        ok(DETAIL | {"id": OTHER}),
        ok(partial | {"type": "dashboard"}),
    )
    with pytest.raises(WriteError) as exc:
        view(writer)
    assert exc.value.outcome == "unknown"
    assert writer.update_view(VIEW, raw_changes={"name": "New"}) == partial
    for _ in range(2):
        with pytest.raises(WriteError) as exc:
            writer.update_view(VIEW, raw_changes={"name": "New"})
        assert exc.value.outcome == "unknown"


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"type": "board"},
        {"auth": "other"},
        {"view_id": OTHER},
        {"database_id": DB},
        {"data_source_id": SOURCE},
        {"create_database": {}},
        {"parent": PARENT},
        {"name": None},
        {"name": " "},
        {"sorts": None},
        {"sorts": [{"property": PROP, "direction": "up"}]},
        {"filter": None},
        {"filter": {"or": [{"property": "x%"}]}},
        {"configuration": {"type": "dashboard"}},
        {"configuration": {"type": "board", "properties": [{"visible": True}]}},
        {"configuration": {"type": "board", "group_by": {"property_id": TOKEN}}},
        {"configuration": {"type": "timeline", "date_property_id": "bad%"}},
    ],
)
def test_no_silent_patch(writer, notion, bad):
    with pytest.raises(WriteError) as exc:
        writer.update_view(VIEW, raw_changes=bad)
    assert exc.value.outcome == "not_sent" and exc.value.__context__ is None
    assert not notion.requests


@pytest.mark.parametrize(
    "call",
    [
        lambda w: database(w, title=" "),
        lambda w: database(w, title=TOKEN),
        lambda w: database(w, {}),
        lambda w: database(w, {"properties": {"Drop": None}}),
        lambda w: database(
            w, {"properties": {"Link": {"relation": {"database_id": DB}}}}
        ),
        lambda w: view(w, source=DB.replace("-", "")),
        lambda w: view(w, {}),
        lambda w: view(w, BOARD | {"type": "dashboard"}),
        lambda w: view(w, BOARD | {"auth": "other"}),
        lambda w: view(w, BOARD | {"create_database": True}),
        lambda w: view(w, BOARD | {"type": "table"}),
        lambda w: view(w, BOARD | {"filter": {"property": TOKEN}}),
        lambda w: view(w, BOARD | {"filter": {"x": ["z" * 1000] * 501}}),
    ],
)
def test_invalid_before_pacing(writer, notion, clock, call):
    notion.add("POST", "/v1/databases", ok(DATABASE))
    database(writer)
    with pytest.raises(WriteError) as exc:
        call(writer)
    assert (exc.value.kind, exc.value.outcome) == ("invalid", "not_sent")
    assert not clock.sleeps and len(notion.requests) == 1


@pytest.mark.parametrize(
    "bad",
    [
        [],
        {"sorts": {}},
        {"filter": {}},
        {"filter": {"or": []}},
        {"configuration": {"type": "table", "properties": {}}},
        {
            "configuration": {
                "type": "table",
                "properties": [{"property_id": PROP, "visible": 1}],
            }
        },
        {
            "configuration": {
                "type": "board",
                "group_by": {
                    **GROUP,
                    "group_by": "other",
                },
            }
        },
        {
            "configuration": {
                "type": "board",
                "group_by": {
                    **GROUP,
                    "hide_empty_groups": 0,
                },
            }
        },
        {
            "configuration": {
                "type": "board",
                "group_by": {
                    **GROUP,
                    "view_id": OTHER,
                },
            }
        },
        {
            "configuration": {
                "type": "table",
                "properties": [
                    {"property_id": PROP, "visible": True},
                    {"property_id": PROP, "visible": False},
                ],
            }
        },
    ],
)
def test_invalid_configuration(writer, notion, bad):
    with pytest.raises(WriteError) as exc:
        writer.update_view(VIEW, raw_changes=bad)
    assert exc.value.outcome == "not_sent" and not notion.requests


@pytest.mark.parametrize(
    "relation",
    [
        {"data_source_id": PAGE, "type": "single_property", "single_property": {}},
        {"data_source_id": OTHER, "type": "single_property", "dual_property": {}},
        {
            "data_source_id": OTHER,
            "type": "single_property",
            "single_property": {"synced_property_id": PROP},
        },
    ],
)
def test_conflicting_relation(writer, notion, relation):
    with pytest.raises(WriteError) as exc:
        database(writer, {"properties": {"Link": {"relation": relation}}})
    assert exc.value.outcome == "not_sent" and not notion.requests


@pytest.mark.parametrize(
    "changes",
    [
        {"database_id": OTHER},
        {"data_source_id": OTHER},
        {"data_sources": [{"id": SOURCE, "name": "A", "database_id": OTHER}]},
        {"data_sources": [{"id": SOURCE, "name": "A", "parent": PARENT}]},
        {"data_sources": [{"id": SOURCE, "name": "A", "object": "page"}]},
    ],
)
def test_conflicting_backrefs(writer, notion, changes):
    notion.add("POST", "/v1/databases", ok(DATABASE | changes))
    with pytest.raises(WriteError) as exc:
        database(writer)
    assert exc.value.outcome == "unknown"


def test_reuse_initial_table(make_reader, writer, notion):
    table = DETAIL | {"type": "table"}
    path = f"/v1/views/{VIEW}"
    notion.add(
        "GET",
        "/v1/views",
        ok(
            {
                "object": "list",
                "type": "view",
                "view": {},
                "results": [{"object": "view", "id": VIEW}],
                "has_more": False,
                "next_cursor": None,
            }
        ),
    )
    notion.add("GET", path, ok(table))
    notion.add("PATCH", path, ok(table))
    reader = make_reader()
    (ref,) = reader.iter_views(DB)
    current = reader.get_view(ref["id"])
    assert current["type"] == "table" and current["data_source_id"] == SOURCE
    assert current["parent"]["database_id"] == DB
    changes = {
        "filter": {"timestamp": "created_time", "created_time": {"is_not_empty": True}},
        "configuration": {
            "type": "table",
            "properties": [{"property_id": PROP, "visible": True}],
        },
    }
    assert writer.update_view(current["id"], raw_changes=changes) == table
    assert [r.method for r in notion.requests] == ["GET", "GET", "PATCH"]
    assert notion.body(2) == changes


def test_token_in_nested_identity(make_reader, notion):
    with open_writer(token=OTHER) as w:
        with pytest.raises(WriteError) as exc:
            database(w)
        assert exc.value.outcome == "not_sent"
        with pytest.raises(WriteError) as exc:
            w.update_view(OTHER, raw_changes={"name": "A"})
        assert exc.value.outcome == "not_sent" and not notion.requests
        notion.add("POST", "/v1/views", ok(DETAIL | {"id": OTHER}))
        with pytest.raises(WriteError) as exc:
            view(w)
        assert exc.value.outcome == "unknown" and OTHER not in str(exc.value)


def test_wrapped_size_checked_before_pacing(writer, notion, clock, monkeypatch):
    notion.add("POST", "/v1/databases", ok(DATABASE))
    database(writer)
    measured = []

    def reject(body):
        measured.append(body)
        raise ValueError

    monkeypatch.setattr("notion_core._write_payloads.check_size", reject)
    for call in (
        database,
        view,
        lambda w: w.create_linked_view(**LINK, after_block_id=ANCHOR),
        lambda w: w.update_view(VIEW, raw_changes={"name": "X"}),
        lambda w: w.create_page(
            parent={"data_source_id": SOURCE}, raw_properties={}, template_id=OTHER
        ),
    ):
        with pytest.raises(WriteError) as exc:
            call(writer)
        assert exc.value.outcome == "not_sent"
    assert not clock.sleeps and len(notion.requests) == 1
    db, created, linked, changed, page = measured
    assert linked == TABLE | {
        "data_source_id": SOURCE,
        "create_database": {
            "parent": PARENT,
            "position": {"type": "after_block", "block_id": ANCHOR},
        },
    }
    assert db["initial_data_source"] == INITIAL and db["parent"] == PARENT
    assert created == BOARD | {"database_id": DB, "data_source_id": SOURCE}
    assert changed == {"name": "X"} and page["template"]["template_id"] == OTHER


class Once(dict):
    def __iter__(self):
        return iter(tuple(self.keys()))

    def __getitem__(self, key):
        return self.pop(key)


def test_linked_nested_snapshot_once(writer, notion):
    raw = TABLE | {"filter": Once(property=PROP, relation={"contains": PAGE})}
    notion.add("POST", "/v1/views", ok(DETAIL | {"type": "table"}))
    writer.create_linked_view(**(LINK | {"raw_view": raw}))
    assert notion.body(0) == TABLE | {
        "data_source_id": SOURCE,
        "create_database": {"parent": PARENT},
    }


def test_snapshot_once(writer, notion):
    notion.add("POST", "/v1/views", ok(DETAIL))
    view(writer, Once(BOARD))
    assert notion.body(0) == BOARD | {"database_id": DB, "data_source_id": SOURCE}


@pytest.mark.parametrize(
    "reply,outcome",
    [
        (error(400), "rejected"),
        (error(503), "unknown"),
        (httpx.ReadTimeout(TOKEN), "unknown"),
    ],
)
def test_stop_on_failure(writer, notion, reply, outcome):
    notion.add("POST", "/v1/views", reply)
    with pytest.raises(WriteError) as exc:
        view(writer)
    assert exc.value.outcome == outcome and exc.value.__context__ is None
    assert TOKEN not in str(exc.value) and len(notion.requests) == 1
