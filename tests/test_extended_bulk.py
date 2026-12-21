"""Independent operations through a single paced, socket-guarded SDK session."""

from copy import deepcopy
from uuid import UUID

import pytest

from notion_core import bulk
from notion_core.schema import Schema
from notion_core.writes import WriteError, open_writer
from tests.fake_notion import (
    BLOCK_ID,
    DATA_SOURCE_ID,
    DATABASE_ID,
    PAGE_ID,
    PROVIDER_TEXT,
    TOKEN,
    block,
    error,
    listing,
    ok,
)
from tests.test_bulk import CREATE, NEXT, PARENT, PROPS, RECEIPT, UPDATE, ack
from tests.test_content_writes import APPEND, LINE, ONE, PARA, TWO, UPLOAD
from tests.test_provisioning_writes import BOARD, DETAIL, OTHER, VIEW
from tests.test_schema_updates import (
    MOVE,
    NEW,
    PAIR,
    PATH,
    TEXT,
    after,
    prop,
    source,
    status,
)

LINKED = "5" * 32
ANCHOR = block(3)["id"]
PATCH = {"paragraph": PARA["paragraph"]}


@pytest.fixture
def writer(make_reader):
    with open_writer(token=TOKEN, min_interval_seconds=0.5) as session:
        yield session


def schema_item():
    return bulk.UpdateSchema(
        "schema", DATA_SOURCE_ID, Schema(source()), {"New": TEXT}, {}
    )


def changed():
    raw = source()
    raw["properties"]["New"] = prop("New", "new", "rich_text")
    return raw


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_order_and_detachment(make_reader, notion, clock, version):
    children = deepcopy([PARA, LINE])
    view = deepcopy(BOARD)
    schema = schema_item()
    target = block(4)["id"]
    items = [
        bulk.Create("page", PARENT, PROPS, children),
        UPDATE,
        bulk.AppendChildren("append", PAGE_ID, children, ANCHOR),
        bulk.UpdateBlock("block", target, PATCH),
        schema,
        bulk.CreateView("view", DATABASE_ID, DATA_SOURCE_ID, view),
        bulk.CreateLinkedView("link", PAGE_ID, DATA_SOURCE_ID, view, ANCHOR),
        bulk.UpdateView("change", OTHER, {"name": "new"}),
    ]
    notion.add("POST", "/v1/pages", ok(RECEIPT))
    notion.add("PATCH", f"/v1/pages/{PAGE_ID}", ok(RECEIPT | {"id": PAGE_ID}))
    notion.add("PATCH", APPEND, ok(listing([ONE, TWO])))
    notion.add("PATCH", f"/v1/blocks/{target}", ok(ONE | {"id": target}))
    notion.add("GET", PATH, ok(source()), ok(changed()))
    notion.add("PATCH", PATH, ok(changed()))
    linked = DETAIL | {
        "id": "6" * 32,
        "parent": DETAIL["parent"] | {"database_id": LINKED},
    }
    notion.add("POST", "/v1/views", ok(DETAIL), ok(linked))
    notion.add("PATCH", f"/v1/views/{OTHER}", ok(DETAIL | {"id": OTHER}))
    checkpoints = []
    verified = []
    with open_writer(
        token=TOKEN, notion_version=version, min_interval_seconds=0.5
    ) as w:
        batch = bulk.prepare(w, items)
        children[0].clear()
        view.clear()
        schema.additions.clear()
        assert not notion.requests
        report = batch.run(
            checkpoint=lambda r: checkpoints.append(r) is None,
            verify=lambda r: verified.append(r.key) is None,
        )
    assert report.stop_reason is None
    assert verified == list(batch.keys)
    assert checkpoints[2::3] == list(report.results)
    assert all(r.verification == "passed" for r in report.results)
    assert report.results[2].block_ids == (BLOCK_ID, TWO["id"])
    assert report.results[3].block_ids == (target,)
    assert report.results[4].data_source_id == DATA_SOURCE_ID
    assert report.results[5].view_id == VIEW
    assert report.results[6].database_id == LINKED
    assert report.results[7].view_id == OTHER
    assert "private" not in repr((items, batch, report, checkpoints))
    assert [r.method for r in notion.requests] == [
        "POST",
        "PATCH",
        "PATCH",
        "PATCH",
        "GET",
        "PATCH",
        "GET",
        "POST",
        "POST",
        "PATCH",
    ]
    assert all(r.headers["Notion-Version"] == version for r in notion.requests)
    assert clock.sleeps == [0.5] * 9
    assert notion.body(0)["children"] == [PARA, LINE]
    placement = (
        {"after": ANCHOR}
        if version == "2025-09-03"
        else {"position": {"type": "after_block", "after_block": {"id": ANCHOR}}}
    )
    assert notion.body(2) == {"children": [PARA, LINE], **placement}
    assert notion.body(5) == {"properties": {"New": TEXT}}
    assert notion.body(7) == BOARD | PARENT | {"database_id": DATABASE_ID}
    assert notion.body(8)["create_database"]["position"]["block_id"] == ANCHOR


@pytest.mark.parametrize("stage", range(3))
@pytest.mark.parametrize("header", ["12", PROVIDER_TEXT, None])
@pytest.mark.parametrize("fail_checkpoint", [True, False])
def test_backpressure(writer, notion, stage, header, fail_checkpoint):
    replies = [ok(source()), ok(changed()), ok(changed())]
    if header is None:
        replies[stage] = error(429)
    else:
        replies[stage].headers["Retry-After"] = header
    notion.add("GET", PATH, replies[0], replies[2])
    notion.add("PATCH", PATH, replies[1])
    report = bulk.prepare(writer, [schema_item(), CREATE]).run(
        checkpoint=lambda r: r.outcome == "in_flight" or not fail_checkpoint,
        verify=lambda r: pytest.fail("must stop"),
    )
    result, tail = report.results
    assert result.backpressure is True
    assert result.retry_after == (12 if header == "12" else None)
    expected = (
        ["not_sent", "unknown", "success"]
        if header
        else ["not_sent", "rejected", "unknown"]
    )
    assert result.outcome == expected[stage]
    stop = "unknown" if result.outcome == "unknown" else "limited"
    assert report.stop_reason == ("checkpoint" if fail_checkpoint else stop)
    assert tail.outcome == "not_sent" and len(notion.requests) == stage + 1
    assert PROVIDER_TEXT not in repr(report)


@pytest.mark.parametrize("fail_checkpoint", [False, True])
@pytest.mark.parametrize(
    "item,method,path,receipt,ids",
    [
        (CREATE, "POST", "/v1/pages", RECEIPT, {"page_id": RECEIPT["id"]}),
        (
            UPDATE,
            "PATCH",
            f"/v1/pages/{PAGE_ID}",
            RECEIPT | {"id": PAGE_ID},
            {"page_id": PAGE_ID},
        ),
        (
            bulk.AppendChildren("append", PAGE_ID, [PARA, LINE]),
            "PATCH",
            APPEND,
            listing([ONE, TWO]),
            {"block_ids": (BLOCK_ID, TWO["id"])},
        ),
        (
            bulk.UpdateBlock("block", BLOCK_ID, PATCH),
            "PATCH",
            f"/v1/blocks/{BLOCK_ID}",
            ONE,
            {"block_ids": (BLOCK_ID,)},
        ),
        (
            bulk.CreateView("view", DATABASE_ID, DATA_SOURCE_ID, BOARD),
            "POST",
            "/v1/views",
            DETAIL,
            {
                "view_id": VIEW,
                "database_id": DATABASE_ID,
                "data_source_id": DATA_SOURCE_ID,
            },
        ),
        (
            bulk.CreateLinkedView("link", PAGE_ID, DATA_SOURCE_ID, BOARD),
            "POST",
            "/v1/views",
            DETAIL | {"parent": {"type": "database_id", "database_id": LINKED}},
            {"view_id": VIEW, "database_id": LINKED, "data_source_id": DATA_SOURCE_ID},
        ),
        (
            bulk.UpdateView("change", VIEW, {"name": "new"}),
            "PATCH",
            f"/v1/views/{VIEW}",
            DETAIL,
            {
                "view_id": VIEW,
                "database_id": DATABASE_ID,
                "data_source_id": DATA_SOURCE_ID,
            },
        ),
    ],
)
def test_receipt_pressure_code_on_success(
    writer, notion, item, method, path, receipt, ids, fail_checkpoint
):
    notion.add(method, path, ok(receipt | {"code": "rate_limited"}))
    checkpoints = []
    verified = []

    def checkpoint(result):
        checkpoints.append(result)
        return result.outcome == "in_flight" or not fail_checkpoint

    report = bulk.prepare(writer, [item, NEXT]).run(
        checkpoint=checkpoint, verify=lambda r: verified.append(r) is None
    )
    result, tail = report.results
    assert result == bulk.Result(item.key, "success", backpressure=True, **ids)
    assert [r.outcome for r in checkpoints] == ["in_flight", "success"]
    assert checkpoints[-1] == result
    assert report.stop_reason == ("checkpoint" if fail_checkpoint else "limited")
    assert not verified and tail.outcome == "not_sent" and len(notion.requests) == 1
    assert not writer._session._http.event_hooks["response"]


def test_invalid_tail(writer, notion):
    for tail in [
        bulk.AppendChildren("x", PAGE_ID, [LINE] * 101),
        bulk.AppendChildren("x", PAGE_ID, [{"type": "image", "image": UPLOAD}]),
        bulk.UpdateBlock("x", PAGE_ID, {"archived": True}),
        bulk.UpdateView("x", VIEW, {"name": TOKEN}),
        bulk.CreateLinkedView("x", PAGE_ID, DATA_SOURCE_ID, BOARD, PAGE_ID),
        bulk.CreateView("x", PAGE_ID, DATA_SOURCE_ID, BOARD),
        bulk.UpdateSchema("x", DATA_SOURCE_ID, Schema(source()), {}, {}),
        bulk.Create("x", PARENT, PROPS, []),
        bulk.UpdateBlock("x", DATABASE_ID, PATCH),
    ]:
        with pytest.raises(WriteError) as exc:
            bulk.prepare(writer, [CREATE, schema_item(), tail])
        assert exc.value.outcome == "not_sent" and exc.value.__context__ is None
    assert not notion.requests


def test_duplicate_targets(writer, notion):
    with pytest.raises(WriteError):
        bulk.prepare(
            writer,
            [
                bulk.UpdateBlock("x", BLOCK_ID, PATCH),
                bulk.UpdateBlock("y", UUID(BLOCK_ID).hex.upper(), PATCH),
            ],
        )
    assert not notion.requests


@pytest.mark.parametrize("stage", range(3))
def test_schema_incomplete(writer, notion, stage):
    raw = [source(), changed(), changed()]
    raw[stage]["request_status"] = {"type": "complete", "is_incomplete": True}
    notion.add("GET", PATH, ok(raw[0]), ok(raw[2]))
    notion.add("PATCH", PATH, ok(raw[1]))
    report = bulk.prepare(writer, [schema_item(), CREATE]).run(checkpoint=ack)
    assert report.results[0].outcome == ("unknown" if stage else "not_sent")
    assert len(notion.requests) == stage + 1


def test_drift_and_refusal(writer, notion):
    assert (
        bulk.prepare(writer, [schema_item()])
        .run(checkpoint=lambda r: False)
        .stop_reason
        == "checkpoint"
    )
    assert not notion.requests
    notion.add("GET", PATH, ok(changed()))
    report = bulk.prepare(writer, [schema_item()]).run(checkpoint=ack)
    assert report.results[0].outcome == "not_sent"
    assert len(notion.requests) == 1


def test_interrupt(writer, notion):
    def interrupt(request):
        raise KeyboardInterrupt

    notion.add("GET", PATH, ok(source()), interrupt)
    notion.add("PATCH", PATH, ok(changed()))
    batch = bulk.prepare(writer, [schema_item()])
    with pytest.raises(KeyboardInterrupt):
        batch.run(checkpoint=ack)
    assert not writer._session._http.event_hooks["response"]
    assert writer._schema_guard is None
    with pytest.raises(WriteError):
        batch.run(checkpoint=ack)


@pytest.mark.parametrize(
    "override", [{"partial": True}, {"block_id": OTHER}, {"id": VIEW}]
)
def test_block_receipt(writer, notion, override):
    notion.add("PATCH", APPEND, ok(listing([ONE | override])))
    report = bulk.prepare(
        writer,
        [
            bulk.AppendChildren("x", PAGE_ID, [PARA]),
            bulk.UpdateView("y", VIEW, {"name": "new"}),
        ],
    ).run(checkpoint=ack)
    assert report.stop_reason == "unknown" and report.results[0].block_ids == ()


def test_repeat_creates(writer, notion):
    items = [
        bulk.CreateView(str(i), DATABASE_ID, DATA_SOURCE_ID, BOARD) for i in range(3)
    ]
    notion.add("POST", "/v1/views", ok(DETAIL), ok(DETAIL | {"id": OTHER}), ok(DETAIL))
    report = bulk.prepare(writer, items).run(checkpoint=ack)
    assert [r.outcome for r in report.results] == ["success", "success", "unknown"]


@pytest.mark.parametrize("reverse", [False, True])
def test_linked_database_is_new(writer, notion, reverse):
    items = [
        bulk.CreateLinkedView("link", PAGE_ID, DATA_SOURCE_ID, BOARD),
        bulk.UpdateView("old", OTHER, {"name": "changed"}),
    ]
    if reverse:
        items.reverse()
    notion.add("POST", "/v1/views", ok(DETAIL))
    notion.add("PATCH", f"/v1/views/{OTHER}", ok(DETAIL | {"id": OTHER}))
    report = bulk.prepare(writer, items).run(checkpoint=ack)
    assert [r.outcome for r in report.results] == ["success", "unknown"]


@pytest.mark.parametrize(
    "override",
    [
        {"view_id": OTHER},
        {"page_id": PAGE_ID},
        {"partial": True},
        {"request_status": {"type": "complete", "has_more": True}},
    ],
)
def test_view_receipt(writer, notion, override):
    notion.add("POST", "/v1/views", ok(DETAIL | override))
    item = bulk.CreateView("v", DATABASE_ID, DATA_SOURCE_ID, BOARD)
    report = bulk.prepare(writer, [item, CREATE]).run(checkpoint=ack)
    assert report.stop_reason == "unknown" and report.results[0].view_id is None


def test_stateful_children(writer, notion):
    class Once(list):
        def __iter__(self):
            if self:
                raise AssertionError
            child = PARA.copy()
            yield child
            child.clear()
            child.update(LINE)
            yield child
            self.append(None)

    notion.add("PATCH", APPEND, ok(listing([ONE, TWO])))
    batch = bulk.prepare(writer, [bulk.AppendChildren("x", PAGE_ID, Once())])
    report = batch.run(checkpoint=ack, verify=lambda r: False)
    assert report.stop_reason == "verification"
    assert report.results[0].block_ids == (BLOCK_ID, TWO["id"])
    assert notion.body(0) == {"children": [PARA, LINE]}


def test_wire_limit_includes_children(writer, notion):
    props = {"x": {"text": "x" * 499_850}}
    bulk.prepare(writer, [bulk.Create("s", PARENT, props)])
    with pytest.raises(WriteError):
        bulk.prepare(
            writer, [schema_item(), bulk.Create("s", PARENT, props, [PARA, LINE])]
        )
    assert not notion.requests


@pytest.mark.parametrize("stage", range(3))
def test_rate_code_without_header(writer, notion, stage):
    replies = [ok(source()), ok(changed()), ok(changed())]
    replies[stage] = error(500, "rate_limited")
    notion.add("GET", PATH, replies[0], replies[2])
    notion.add("PATCH", PATH, replies[1])
    report = bulk.prepare(writer, [schema_item(), CREATE]).run(checkpoint=ack)
    assert report.results[0].backpressure and report.results[0].retry_after is None
    assert report.results[0].outcome == ("unknown" if stage else "not_sent")
    assert len(notion.requests) == stage + 1


def test_malformed_after_backpressure(writer, notion):
    response = ok(listing([ONE], partial=True))
    response.headers["Retry-After"] = PROVIDER_TEXT
    notion.add("PATCH", APPEND, response)
    report = bulk.prepare(
        writer, [bulk.AppendChildren("x", PAGE_ID, [PARA]), CREATE]
    ).run(checkpoint=lambda r: r.outcome == "in_flight")
    assert report.stop_reason == "checkpoint"
    assert report.results[0].outcome == "unknown" and report.results[0].backpressure
    assert PROVIDER_TEXT not in repr(report)


def test_block_id_echo_with_block_parent(writer, notion):
    parent = {"type": "block_id", "block_id": ANCHOR}
    notion.add(
        "PATCH",
        f"/v1/blocks/{BLOCK_ID}",
        ok(ONE | {"block_id": BLOCK_ID, "parent": parent}),
    )
    report = bulk.prepare(writer, [bulk.UpdateBlock("u", BLOCK_ID, PATCH)]).run(
        checkpoint=ack
    )
    assert report.stop_reason is None


def test_schema_status_delta_is_expanded_once(writer, notion):
    updates = {"%3An": {"name": "Memo"}, **status(NEW, MOVE)}
    item = bulk.UpdateSchema(
        "schema",
        DATA_SOURCE_ID,
        Schema(source()),
        {"Summary": TEXT | {"description": "short"}, "Forward": PAIR},
        updates,
    )
    batch = bulk.prepare(writer, [item])
    updates.clear()
    notion.add("GET", PATH, ok(source()), ok(after()))
    notion.add("PATCH", PATH, ok(after()))
    result = batch.run(checkpoint=ack).results[0]
    assert result.outcome == "success" and result.verification is None
    assert result.database_id == DATABASE_ID
    assert (
        notion.body(1)["properties"]["%3AS"]
        == status({"id": "local"}, MOVE, NEW)["%3AS"]
    )


@pytest.mark.parametrize("fail_checkpoint", [False, True])
def test_invalid_page_pressure_code(writer, notion, fail_checkpoint):
    receipt = RECEIPT | {"id": PROVIDER_TEXT, "code": "rate_limited"}
    notion.add("POST", "/v1/pages", ok(receipt))
    report = bulk.prepare(writer, [CREATE, NEXT]).run(
        checkpoint=lambda r: r.outcome == "in_flight" or not fail_checkpoint
    )
    result, tail = report.results
    assert result.outcome == "unknown" and result.backpressure
    assert report.stop_reason == ("checkpoint" if fail_checkpoint else "unknown")
    assert tail.outcome == "not_sent" and len(notion.requests) == 1
    assert PROVIDER_TEXT not in repr(report)


@pytest.mark.parametrize("fail_checkpoint", [False, True])
@pytest.mark.parametrize("malformed", [False, True])
@pytest.mark.parametrize("stage", range(3))
def test_schema_pressure_code_on_success(
    writer, notion, stage, malformed, fail_checkpoint
):
    data = [source(), changed(), changed()]
    data[stage]["code"] = "rate_limited"
    if malformed:
        data[stage]["object"] = PROVIDER_TEXT
    notion.add("GET", PATH, ok(data[0]), ok(data[2]))
    notion.add("PATCH", PATH, ok(data[1]))
    checkpoints = []

    def checkpoint(result):
        checkpoints.append(result)
        return result.outcome == "in_flight" or not fail_checkpoint

    report = bulk.prepare(writer, [schema_item(), CREATE]).run(
        checkpoint=checkpoint, verify=lambda r: pytest.fail("must stop")
    )
    result, tail = report.results
    assert writer._session._on_rate_limit is None
    assert result.backpressure and result.retry_after is None
    final = "unknown" if malformed else "success"
    assert result.outcome == ["not_sent", "unknown", final][stage]
    assert [r.outcome for r in checkpoints] == ["in_flight", result.outcome]
    assert checkpoints[-1] == result
    stop = "unknown" if result.outcome == "unknown" else "limited"
    assert report.stop_reason == ("checkpoint" if fail_checkpoint else stop)
    assert tail.outcome == "not_sent" and len(notion.requests) == stage + 1
    assert PROVIDER_TEXT not in repr(report)


def test_direct_schema_unaffected_by_bulk_guard(writer, notion):
    item = schema_item()
    pressure = ok(source())
    pressure.headers["Retry-After"] = "bad"
    notion.add("GET", PATH, pressure, deepcopy(pressure), ok(changed()))
    notion.add("PATCH", PATH, ok(changed()))
    assert bulk.prepare(writer, [item]).run(checkpoint=ack).stop_reason == "limited"
    assert (
        writer.update_schema(
            DATA_SOURCE_ID, expected=item.expected, additions=item.additions, updates={}
        ).raw
        == changed()
    )
    assert [r.method for r in notion.requests] == ["GET", "GET", "PATCH", "GET"]


def test_schema_readback_identity_drift(writer, notion):
    drift = changed()
    drift["properties"]["New"]["id"] = "drift"
    notion.add("GET", PATH, ok(source()), ok(drift))
    notion.add("PATCH", PATH, ok(changed()))
    report = bulk.prepare(writer, [schema_item(), CREATE]).run(checkpoint=ack)
    assert report.stop_reason == "unknown" and report.results[0].outcome == "unknown"
    assert len(notion.requests) == 3
