"""One real SDK session, synthetic HTTP and no durable state in Core."""

from copy import copy, deepcopy
from dataclasses import FrozenInstanceError
from uuid import UUID

import httpx
import pytest

from notion_core import _reader
from notion_core.bulk import Create, Result, Update, prepare
from notion_core.writes import WriteError, open_writer
from tests.fake_notion import (
    DATA_SOURCE_ID,
    DATABASE_ID,
    PAGE_ID,
    PROVIDER_TEXT,
    TOKEN,
    error,
    ok,
    page,
)

PARENT = {"data_source_id": DATA_SOURCE_ID}
PROPS = {"private": {"checkbox": True}}
CREATE = Create("one", PARENT, PROPS)
NEXT = Create("two", PARENT, PROPS)
UPDATE = Update("three", PAGE_ID, PROPS)
RECEIPT = page() | {"parent": PARENT}


@pytest.fixture
def writer(notion, clock, monkeypatch):
    runtime = clock.runtime(httpx.MockTransport(notion.handler))
    monkeypatch.setattr(_reader, "_runtime", lambda: runtime)
    with open_writer(token=TOKEN, min_interval_seconds=0.5) as w:
        yield w


def ack(result):
    return True


def fail(result):
    raise RuntimeError(PROVIDER_TEXT)


def test_snapshot_between_yields(writer, notion):
    def items():
        props = deepcopy(PROPS)
        yield Create("one", PARENT, props)
        props["private"]["checkbox"] = False
        yield Create("two", PARENT, props)

    notion.add("POST", "/v1/pages", ok(RECEIPT), ok(page(2) | {"parent": PARENT}))
    batch = prepare(writer, items())
    assert not notion.requests
    assert batch.run(checkpoint=ack).stop_reason is None
    assert notion.body(0) == {"parent": PARENT, "properties": PROPS}
    assert notion.body(1) == {
        "parent": PARENT,
        "properties": {"private": {"checkbox": False}},
    }


def test_mixed_plan(writer, notion, clock):
    props = deepcopy(PROPS)
    parent = PARENT.copy()
    items = [Create("one", parent, props), NEXT, Update("three", PAGE_ID, props)]
    batch = prepare(writer, iter(items))
    assert batch.keys == ("one", "two", "three")
    assert "private" not in repr((items, batch))
    parent.clear()
    props["private"].clear()
    items.clear()
    assert not notion.requests
    notion.add("POST", "/v1/pages", ok(RECEIPT), error(400, "validation_error"))
    notion.add("PATCH", f"/v1/pages/{PAGE_ID}", ok(page() | {"id": PAGE_ID}))
    events = []

    def record(result):
        events.append((len(notion.requests), result))
        with pytest.raises(FrozenInstanceError):
            result.key = "changed"
        return True

    report = batch.run(checkpoint=record, verify=record)
    first = Result("one", "success", page()["id"])
    assert report.stop_reason is None
    assert events[:4] == [
        (0, Result("one", "in_flight")),
        (1, first),
        (1, first),
        (1, report.results[0]),
    ]
    assert events[4:6] == [(1, Result("two", "in_flight")), (2, report.results[1])]
    assert events[6] == (2, Result("three", "in_flight", PAGE_ID))
    assert events[-1] == (3, report.results[2])
    assert report.results == (
        Result("one", "success", page()["id"], verification="passed"),
        Result("two", "rejected", None, "invalid", 400, "validation_error"),
        Result("three", "success", PAGE_ID, verification="passed"),
    )
    assert notion.body(0) == notion.body(1) == {"parent": PARENT, "properties": PROPS}
    assert notion.body(2) == {"properties": PROPS}
    assert clock.sleeps == [0.5, 0.5]


@pytest.mark.parametrize(
    "items",
    [
        [],
        [Create(str(i), PARENT, PROPS) for i in range(101)],
        [CREATE, object()],
        [CREATE, CREATE],
        [UPDATE, Update("x", UUID(PAGE_ID).hex.upper(), PROPS)],
        [CREATE, Create("x", {"page_id": PAGE_ID}, PROPS)],
        [CREATE, Update("x", "invalid", PROPS)],
        [CREATE, Create("x", PARENT, {})],
        [CREATE, Update("x", PAGE_ID, {"a": None})],
        [CREATE, Create("x", PARENT, {"a": {"url": TOKEN.replace("_", "%5F")}})],
        [CREATE, Update("x", PAGE_ID, {TOKEN: {}})],
        [CREATE, Create("x", PARENT, {"a": {"files": [{"file_upload": {}}]}})],
        [UPDATE, Create("x", PARENT, {"a": {"files": [{"type": "file_upload"}]}})],
        [UPDATE, Update("x", PAGE_ID, {"a": {"text": "x" * 500_000}})],
        *[[Create(k, PARENT, PROPS)] for k in (None, "", "x\n", TOKEN, "x" * 65)],
    ],
)
def test_invalid_plan(writer, notion, items):
    with pytest.raises(WriteError) as caught:
        prepare(writer, items)
    exc = caught.value
    assert (exc.kind, exc.outcome) == ("invalid", "not_sent")
    assert exc.__context__ is exc.__cause__ is None
    assert TOKEN not in repr(items) + repr(exc)
    assert not notion.requests


@pytest.mark.parametrize("name", ["verify", "checkpoint"])
def test_noncallable_hook(writer, notion, name):
    value = False if name == "verify" else TOKEN
    events = []

    def record(result):
        events.append(result)
        return True

    hooks = {"checkpoint": record, "verify": record, name: value}
    notion.add("POST", "/v1/pages", ok(RECEIPT))
    with pytest.raises(WriteError) as caught:
        prepare(writer, [CREATE]).run(**hooks)
    exc = caught.value
    assert (exc.kind, exc.outcome) == ("invalid", "not_sent")
    assert exc.__context__ is exc.__cause__ is None
    assert TOKEN not in repr(exc)
    assert not events and not notion.requests


def test_a_default_writer_is_paced_by_the_batch(writer, notion, clock):
    notion.add("POST", "/v1/pages", ok(RECEIPT), ok(page(2) | {"parent": PARENT}))
    with open_writer(token=TOKEN) as fast:
        batch = prepare(fast, [CREATE, NEXT])
        assert not notion.requests
        report = batch.run(checkpoint=ack)
        assert [r.outcome for r in report.results] == ["success", "success"]
        # Only the batch is paced: the writer itself keeps no interval.
        assert fast._session._settings.min_interval_seconds == 0.0
    assert clock.sleeps == [pytest.approx(1 / 3)]


def test_a_paced_batch_shares_the_writer_session(writer, notion, clock):
    events = []
    notion.add("PATCH", f"/v1/pages/{PAGE_ID}", ok({"object": "page", "id": PAGE_ID}))
    notion.add("POST", "/v1/pages", ok(RECEIPT), ok(page(2) | {"parent": PARENT}))
    with open_writer(token=TOKEN, on_request=events.append, request_budget=2) as fast:
        # A direct write first: the batch waits a third of a second after it.
        fast.update_page_properties(PAGE_ID, raw_properties=PROPS)
        report = prepare(fast, [CREATE, NEXT]).run(checkpoint=ack)
        assert [r.outcome for r in report.results] == ["success", "not_sent"]
        assert report.results[1].kind == "fatal"
        # Counters, events and the budget are the writer's own.
        assert fast.counters.attempts == 2
        assert fast.counters.refused == 1
        assert len(events) == 2
    assert clock.sleeps == [pytest.approx(1 / 3)]


def test_a_closed_writer_stops_its_paced_batch(notion, clock, monkeypatch):
    runtime = clock.runtime(httpx.MockTransport(notion.handler))
    monkeypatch.setattr(_reader, "_runtime", lambda: runtime)
    with open_writer(token=TOKEN) as fast:
        batch = prepare(fast, [CREATE])
    report = batch.run(checkpoint=ack)
    assert (report.results[0].outcome, report.results[0].kind) == (
        "not_sent",
        "closed",
    )
    assert not notion.requests


def test_a_longer_writer_interval_is_kept(notion, clock, monkeypatch):
    runtime = clock.runtime(httpx.MockTransport(notion.handler))
    monkeypatch.setattr(_reader, "_runtime", lambda: runtime)
    notion.add("POST", "/v1/pages", ok(RECEIPT), ok(page(2) | {"parent": PARENT}))
    with open_writer(token=TOKEN, min_interval_seconds=2.0) as slow:
        prepare(slow, [CREATE, NEXT]).run(checkpoint=ack)
    assert clock.sleeps == [2.0]


def test_limits_and_lifecycle(writer, notion):
    batch = prepare(writer, (Create(str(i), PARENT, PROPS) for i in range(100)))
    writer.close()
    with pytest.raises(WriteError):
        prepare(writer, [CREATE])
    report = batch.run(checkpoint=ack)
    assert report.results[0].kind == "closed"
    assert len(report.results) == 100
    assert all(r.outcome == "not_sent" for r in report.results)
    assert not notion.requests


@pytest.mark.parametrize(
    "changes",
    [
        {"parent": None},
        {"parent": {"data_source_id": DATABASE_ID}},
        {"parent": PARENT | {"workspace": True}},
        {"parent": PARENT | {"database_id": DATA_SOURCE_ID}},
        {"parent": PARENT | {"database_id": page()["id"]}},
        {"id": DATA_SOURCE_ID},
        {"id": UUID(PAGE_ID).hex.upper()},
        {"page_id": PAGE_ID},
        {"data_source_id": DATABASE_ID},
        {"parent_id": DATABASE_ID},
        {"block_id": DATABASE_ID},
        {"has_more": True},
        {"next_url": TOKEN},
        {"is_partial": 0},
        {"partial": True},
        {"request_status": {"type": "complete", "partial": True}},
    ],
)
def test_bad_receipt(writer, notion, changes):
    notion.add("POST", "/v1/pages", ok(RECEIPT | changes))
    report = prepare(writer, [CREATE, UPDATE]).run(checkpoint=ack)
    assert report.stop_reason == "unknown"
    assert report.results[0] == Result("one", "unknown", kind="malformed")
    assert report.results[1].outcome == "not_sent"
    assert TOKEN not in repr(report)


@pytest.mark.parametrize(
    "changes",
    [
        {"partial": True},
        {"parent": {"page_id": PAGE_ID}},
        {"parent": PARENT | {"request_status": {"type": "incomplete"}}},
        {"parent": PARENT | {"request_status": None}},
        *[
            {"parent": parent, name: uid}
            for parent in (
                {"workspace": True},
                {"page_id": page(3)["id"]},
                {"block_id": page(3)["id"]},
            )
            for name, uid in (PARENT | {"database_id": DATABASE_ID}).items()
        ],
        {"parent": PARENT | {"type": "page_id"}},
        {"parent": PARENT | {"database_id": None}},
        {"parent": PARENT | {"database_id": page()["id"]}},
        {"parent": PARENT | {"database_id": page(2)["id"]}},
    ],
)
def test_update_contradictions(writer, notion, changes):
    parent = PARENT | {"type": "data_source_id", "database_id": DATABASE_ID}
    notion.add("POST", "/v1/pages", ok(RECEIPT | {"parent": parent}), ok(RECEIPT))
    reply = page() | {"id": PAGE_ID} | changes
    notion.add("PATCH", f"/v1/pages/{PAGE_ID}", ok(reply))
    report = prepare(writer, [CREATE, UPDATE, NEXT]).run(checkpoint=ack)
    assert [r.outcome for r in report.results] == ["success", "unknown", "not_sent"]
    assert report.stop_reason == "unknown"
    assert len(notion.requests) == 2


@pytest.mark.parametrize("marker", ["incomplete", "is_incomplete"])
@pytest.mark.parametrize("value", [True, 0, None, False])
@pytest.mark.parametrize("location", ["page", "status", "parent", "parent_status"])
def test_completion_markers(writer, notion, marker, value, location):
    status = {"type": "complete"}
    parent_status = status.copy()
    parent: dict[str, object] = PARENT | {"database_id": DATABASE_ID}
    if location == "parent_status":
        parent["request_status"] = parent_status
    reply = RECEIPT | {
        "request_status": status,
        "parent": parent,
        "data_source_id": UUID(DATA_SOURCE_ID).hex.upper(),
        "database_id": DATABASE_ID,
    }
    targets = {
        "page": reply,
        "status": status,
        "parent": parent,
        "parent_status": parent_status,
    }
    targets[location][marker] = value
    notion.add("POST", "/v1/pages", ok(reply))
    report = prepare(writer, [CREATE]).run(checkpoint=ack)
    if value is False:
        assert report.results == (Result("one", "success", page()["id"]),)
    else:
        assert report.results == (Result("one", "unknown", kind="malformed"),)
        assert report.stop_reason == "unknown"
    assert len(notion.requests) == 1


@pytest.mark.parametrize("item", [CREATE, UPDATE])
@pytest.mark.parametrize(
    "invalid",
    [
        {},
        {"has_more": True},
        {"has_more": 0},
        {"next_cursor": "cursor"},
        {"next_url": "url"},
        {"incomplete_reason": "limit"},
    ],
)
def test_parent_terminal_metadata(writer, notion, item, invalid):
    parent = PARENT | {
        "has_more": False,
        "next_cursor": None,
        "next_url": None,
        "incomplete_reason": None,
    }
    reply = RECEIPT | {"parent": parent | invalid}
    if item is CREATE:
        notion.add("POST", "/v1/pages", ok(reply))
        target = None
    else:
        notion.add("PATCH", f"/v1/pages/{PAGE_ID}", ok(reply | {"id": PAGE_ID}))
        target = PAGE_ID
    report = prepare(writer, [item]).run(checkpoint=ack)
    if invalid:
        assert report.results == (Result(item.key, "unknown", target, "malformed"),)
        assert report.stop_reason == "unknown"
    else:
        assert report.results == (Result(item.key, "success", target or page()["id"]),)
        assert report.stop_reason is None


def test_success_with_backpressure(writer, notion):
    reply = ok(RECEIPT)
    reply.headers["Retry-After"] = "Fri, 02 Jan 2026 03:04:15 GMT"
    notion.add("POST", "/v1/pages", reply)
    report = prepare(writer, [CREATE, NEXT]).run(checkpoint=ack, verify=fail)
    assert report.stop_reason == "limited"
    assert report.results[0] == Result(
        "one", "success", page()["id"], retry_after=10, backpressure=True
    )
    assert report.results[1].outcome == "not_sent"


def test_checkpoint_failure_on_rejection(writer, notion):
    notion.add("POST", "/v1/pages", error(429, headers={"Retry-After": "600"}))
    report = prepare(writer, [CREATE, NEXT]).run(
        checkpoint=lambda result: result.outcome == "in_flight"
    )
    assert report.stop_reason == "checkpoint"
    assert report.results[0].retry_after == 600
    assert report.results[0].outcome == "rejected"
    assert report.results[1].outcome == "not_sent"


def test_duplicate_receipt(writer, notion):
    notion.add("POST", "/v1/pages", ok(RECEIPT), ok(RECEIPT))
    report = prepare(writer, [CREATE, NEXT]).run(checkpoint=ack)
    assert [r.outcome for r in report.results] == ["success", "unknown"]


@pytest.mark.parametrize(
    "reply,outcome,reason,delay",
    [
        (error(429), "rejected", "limited", None),
        (error(429, headers={"Retry-After": "999999"}), "rejected", "limited", 999999),
        (error(400, "rate_limited"), "rejected", "limited", None),
        (error(403), "rejected", "failed", None),
        (error(408), "unknown", "unknown", None),
        (error(529), "unknown", "unknown", None),
        (error(500, headers={"Retry-After": "9"}), "unknown", "unknown", 9),
        (httpx.ReadTimeout(TOKEN), "unknown", "unknown", None),
        (ok(page()), "unknown", "unknown", None),
    ],
)
def test_stop(writer, notion, clock, reply, outcome, reason, delay):
    notion.add("POST", "/v1/pages", reply)
    report = prepare(writer, [CREATE, NEXT]).run(checkpoint=ack)
    assert report.stop_reason == reason
    assert [r.outcome for r in report.results] == [outcome, "not_sent"]
    assert report.results[0].retry_after == delay
    assert TOKEN not in repr(report) and PROVIDER_TEXT not in repr(report)
    assert not clock.sleeps and len(notion.requests) == 1


@pytest.mark.parametrize("value,delay", [("0", 0), ("bad", None), ("9" * 400, None)])
def test_retry_header_even_on_validation(writer, notion, value, delay):
    reply = error(400, "validation_error", headers={"Retry-After": value})
    notion.add("POST", "/v1/pages", reply)
    report = prepare(writer, [CREATE, NEXT]).run(checkpoint=ack)
    assert report.stop_reason == "limited" and report.results[0].retry_after == delay
    assert not writer._session._http.event_hooks["response"]


@pytest.mark.parametrize("hook", [fail, lambda _: 1, lambda _: False])
@pytest.mark.parametrize("stage", ["intent", "receipt", "verify", "verified"])
def test_hook_failure(writer, notion, hook, stage):
    events = []
    notion.add("POST", "/v1/pages", ok(RECEIPT))

    def checkpoint(result):
        current = ["intent", "receipt", "verified"][len(events)]
        events.append(result)
        return hook(result) if current == stage else True

    report = prepare(writer, [CREATE, NEXT]).run(
        checkpoint=checkpoint, verify=hook if stage == "verify" else ack
    )
    assert report.stop_reason == ("verification" if stage == "verify" else "checkpoint")
    assert report.results[1].outcome == "not_sent"
    assert PROVIDER_TEXT not in repr(report)
    result = report.results[0]
    if stage == "intent":
        assert not notion.requests and result.outcome == "not_sent"
    else:
        assert result.outcome == "success" and result.page_id == page()["id"]
        assert result == events[-1]
        assert (
            result.verification
            == {
                "receipt": None,
                "verify": "failed",
                "verified": "passed",
            }[stage]
        )


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_interrupted_intent_and_recovery(writer, notion, interrupt):
    batch = prepare(writer, [CREATE, NEXT])
    aliases = [batch, copy(batch), deepcopy(batch)]
    journal = {}

    def claim(result):
        if result.outcome == "in_flight" and result.key in journal:
            return False
        journal[result.key] = result
        return True

    def stop(request):
        with pytest.raises(WriteError):
            batch.run(checkpoint=ack)
        raise interrupt

    notion.add("POST", "/v1/pages", stop, ok(RECEIPT))
    with pytest.raises(interrupt):
        batch.run(checkpoint=claim)
    assert journal["one"].outcome == "in_flight"
    for alias in aliases:
        with pytest.raises(WriteError):
            alias.run(checkpoint=ack)
    assert prepare(writer, [CREATE]).run(checkpoint=claim).stop_reason == "checkpoint"
    assert prepare(writer, [NEXT]).run(checkpoint=claim).stop_reason is None
    assert len(notion.requests) == 2


def test_cancel_after_success(writer, notion):
    batch = prepare(writer, [CREATE, NEXT])
    notion.add("POST", "/v1/pages", ok(RECEIPT))
    report = batch.run(checkpoint=lambda result: result.key != "two")
    assert report.stop_reason == "checkpoint"
    assert [r.outcome for r in report.results] == ["success", "not_sent"]
    assert len(notion.requests) == 1
    with pytest.raises(WriteError):
        batch.run(checkpoint=ack)


def test_interrupted_verification(writer, notion):
    batch = prepare(writer, [CREATE, NEXT])
    events = []

    def record(result):
        events.append(result)
        return True

    def interrupt(result):
        raise KeyboardInterrupt

    notion.add("POST", "/v1/pages", ok(RECEIPT))
    with pytest.raises(KeyboardInterrupt):
        batch.run(checkpoint=record, verify=interrupt)
    assert events[-1] == Result("one", "success", page()["id"])
    with pytest.raises(WriteError):
        batch.run(checkpoint=ack)
    assert len(notion.requests) == 1


def test_exception_after_dispatch(writer, notion, monkeypatch):
    send = writer.create_page

    def broken(**kwargs):
        send(**kwargs)
        raise RuntimeError(TOKEN)

    monkeypatch.setattr(writer, "create_page", broken)
    notion.add("POST", "/v1/pages", ok(RECEIPT))
    report = prepare(writer, [CREATE, NEXT]).run(checkpoint=ack)
    assert [r.outcome for r in report.results] == ["unknown", "not_sent"]
    assert TOKEN not in repr(report)
