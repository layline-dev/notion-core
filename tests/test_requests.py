"""Request events, session counters and the request budget."""

import dataclasses
import inspect
import pickle
from io import BytesIO
from typing import Any

import httpx
import pytest

from notion_core import ReadError, RequestCounters, RequestEvent, _reader, open_reader
from notion_core._requests import endpoint
from notion_core.bulk import Create, prepare
from notion_core.writes import WriteError, open_writer
from tests.conftest import MakeReader
from tests.fake_notion import (
    BLOCK_ID,
    DATA_SOURCE_ID,
    DATABASE_ID,
    PAGE_ID,
    PROVIDER_TEXT,
    TOKEN,
    FakeClock,
    FakeNotion,
    error,
    listing,
    ok,
    page,
)

PAGE_PATH = f"/v1/pages/{PAGE_ID}"


def limited(delay: str) -> httpx.Response:
    return error(429, "rate_limited", headers={"Retry-After": delay})


@pytest.fixture(autouse=True)
def wire(notion: FakeNotion, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    # Writers are opened with open_writer directly; readers use make_reader.
    runtime = clock.runtime(httpx.MockTransport(notion.handler))
    monkeypatch.setattr(_reader, "_runtime", lambda: runtime)


def test_one_event_per_attempt_after_it_ends(
    make_reader: MakeReader, notion: FakeNotion, clock: FakeClock
) -> None:
    events: list[RequestEvent] = []
    notion.add(
        "GET", PAGE_PATH, limited("2"), error(503, "service_unavailable"), ok(page())
    )
    reader = make_reader(max_attempts=3, on_request=events.append)
    reader.get_page(PAGE_ID)
    assert events == [
        RequestEvent("pages.retrieve", "GET", 429, 0.0, 1, True, 2.0),
        RequestEvent("pages.retrieve", "GET", 503, 0.0, 2, False, None),
        RequestEvent("pages.retrieve", "GET", 200, 0.0, 3, False, None),
    ]
    assert len(notion.requests) == 3
    counters = reader.counters
    assert counters == RequestCounters(
        attempts=3,
        succeeded=1,
        failed={"limited": 1, "transient": 1},
        rate_limited=1,
        refused=0,
        waited_seconds=2.0 + 2 * 0.5,
        observer_errors=0,
    )


def test_duration_is_measured_around_the_attempt(
    make_reader: MakeReader, notion: FakeNotion, clock: FakeClock
) -> None:
    events: list[RequestEvent] = []

    def slow(request: httpx.Request) -> httpx.Response:
        clock.now_monotonic += 1.25
        return ok(page())

    notion.add("GET", PAGE_PATH, slow)
    make_reader(on_request=events.append).get_page(PAGE_ID)
    assert events[0].duration_seconds == 1.25


def test_a_timeout_has_no_status(make_reader: MakeReader, notion: FakeNotion) -> None:
    events: list[RequestEvent] = []
    notion.add("GET", PAGE_PATH, httpx.ReadTimeout(TOKEN))
    with pytest.raises(ReadError):
        make_reader(on_request=events.append).get_page(PAGE_ID)
    assert events == [RequestEvent("pages.retrieve", "GET", None, 0.0, 1, False, None)]


def test_events_carry_nothing_from_the_request_or_answer(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    events: list[RequestEvent] = []
    notion.add("GET", PAGE_PATH, error(404, "object_not_found"))
    notion.add(
        "POST", f"/v1/data_sources/{DATA_SOURCE_ID}/query", ok(listing([page()]))
    )
    reader = make_reader(on_request=events.append)
    with pytest.raises(ReadError):
        reader.get_page(PAGE_ID)
    list(reader.query_pages(DATA_SOURCE_ID, filter={"property": "secret name"}))
    assert [e.endpoint for e in events] == ["pages.retrieve", "data_sources.query"]
    text = repr(events) + repr([dataclasses.asdict(e) for e in events])
    for value in (TOKEN, PROVIDER_TEXT, PAGE_ID, DATA_SOURCE_ID, "secret", "http"):
        assert value not in text
    assert {f.name for f in dataclasses.fields(RequestEvent)} == {
        "endpoint",
        "method",
        "status",
        "duration_seconds",
        "attempt",
        "rate_limited",
        "retry_after",
    }
    with pytest.raises(dataclasses.FrozenInstanceError):
        events[0].status = 1  # type: ignore[misc]
    # Our own value, round-tripped in-process.
    assert pickle.loads(pickle.dumps(events[0])) == events[0]  # noqa: S301


@pytest.mark.parametrize(
    ("method", "path", "family"),
    [
        ("GET", f"/v1/databases/{DATABASE_ID}", "databases.retrieve"),
        ("POST", "/v1/databases", "databases.create"),
        ("GET", f"/v1/data_sources/{DATA_SOURCE_ID}", "data_sources.retrieve"),
        ("PATCH", f"/v1/data_sources/{DATA_SOURCE_ID}", "data_sources.update"),
        ("POST", f"/v1/data_sources/{DATA_SOURCE_ID}/query", "data_sources.query"),
        (
            "GET",
            f"/v1/data_sources/{DATA_SOURCE_ID}/templates",
            "data_sources.list_templates",
        ),
        ("GET", "/v1/views", "views.list"),
        ("POST", "/v1/views", "views.create"),
        ("GET", f"/v1/views/{PAGE_ID}", "views.retrieve"),
        ("PATCH", f"/v1/views/{PAGE_ID}", "views.update"),
        ("GET", PAGE_PATH, "pages.retrieve"),
        ("PATCH", PAGE_PATH, "pages.update"),
        ("POST", "/v1/pages", "pages.create"),
        ("GET", f"{PAGE_PATH}/properties/%3AUPa", "pages.properties.retrieve"),
        ("GET", f"/v1/blocks/{BLOCK_ID}", "blocks.retrieve"),
        ("PATCH", f"/v1/blocks/{BLOCK_ID}", "blocks.update"),
        ("GET", f"/v1/blocks/{BLOCK_ID}/children", "blocks.children.list"),
        ("PATCH", f"/v1/blocks/{BLOCK_ID}/children", "blocks.children.append"),
        ("POST", "/v1/file_uploads", "file_uploads.create"),
        ("GET", f"/v1/file_uploads/{BLOCK_ID}", "file_uploads.retrieve"),
        ("POST", f"/v1/file_uploads/{BLOCK_ID}/send", "file_uploads.send"),
        ("POST", f"/v1/file_uploads/{BLOCK_ID}/complete", "file_uploads.complete"),
        ("DELETE", f"/v1/blocks/{BLOCK_ID}", "other"),
        ("GET", "/v1/users", "other"),
        ("GET", "/elsewhere/pages/x", "other"),
        ("GET", "/v1/pages/x/properties/y/z", "other"),
    ],
)
def test_endpoint_families(method: str, path: str, family: str) -> None:
    assert endpoint(method, path) == family


def test_a_raising_observer_changes_nothing(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    calls = []

    def broken(event: RequestEvent) -> None:
        calls.append(event)
        raise RuntimeError(TOKEN)

    notion.add("GET", PAGE_PATH, ok(page()), error(404, "object_not_found"))
    reader = make_reader(on_request=broken)
    assert reader.get_page(PAGE_ID) == page()
    with pytest.raises(ReadError) as caught:
        reader.get_page(PAGE_ID)
    assert caught.value.kind == "missing"
    assert caught.value.__context__ is None
    assert len(calls) == 2
    assert reader.counters.observer_errors == 2
    assert reader.counters.succeeded == 1


def test_an_interrupting_observer_is_not_swallowed(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    def interrupt(event: RequestEvent) -> None:
        raise KeyboardInterrupt

    notion.add("GET", PAGE_PATH, ok(page()))
    with pytest.raises(KeyboardInterrupt):
        make_reader(on_request=interrupt).get_page(PAGE_ID)


def test_an_observer_cannot_make_requests(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    nested: list[BaseException] = []
    reader: Any = None

    def reenter(event: RequestEvent) -> None:
        try:
            reader.get_page(PAGE_ID)
        except ReadError as exc:
            nested.append(exc)
            raise

    notion.add("GET", PAGE_PATH, ok(page()))
    reader = make_reader(on_request=reenter)
    reader.get_page(PAGE_ID)
    (refusal,) = nested
    assert isinstance(refusal, ReadError) and refusal.kind == "fatal"
    assert len(notion.requests) == 1
    assert reader.counters.refused == 1 and reader.counters.observer_errors == 1


def test_no_hooks_without_an_observer(make_reader: MakeReader) -> None:
    reader = make_reader()
    assert not reader._http.event_hooks["request"]
    assert not reader._http.event_hooks["response"]
    assert reader.counters == RequestCounters()


def test_counters_are_a_detached_read_only_snapshot(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    notion.add("GET", PAGE_PATH, error(404, "object_not_found"), ok(page()))
    reader = make_reader()
    with pytest.raises(ReadError):
        reader.get_page(PAGE_ID)
    before = reader.counters
    reader.get_page(PAGE_ID)
    assert before.attempts == 1 and dict(before.failed) == {"missing": 1}
    assert reader.counters.attempts == 2
    with pytest.raises(TypeError):
        before.failed["missing"] = 5  # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
        before.attempts = 0  # type: ignore[misc]


def test_pacing_waits_are_counted(
    make_reader: MakeReader, notion: FakeNotion, clock: FakeClock
) -> None:
    notion.add("GET", PAGE_PATH, ok(page()), ok(page()))
    reader = make_reader(min_interval_seconds=1.5)
    reader.get_page(PAGE_ID)
    reader.get_page(PAGE_ID)
    assert clock.sleeps == [1.5]
    assert reader.counters.waited_seconds == 1.5


@pytest.mark.parametrize("budget", [True, 0, -1, 1.0, "2"])
def test_invalid_budget(make_reader: MakeReader, budget: object) -> None:
    with pytest.raises(ReadError) as caught:
        make_reader(request_budget=budget)
    assert caught.value.kind == "invalid"
    assert "request_budget" in str(caught.value)


@pytest.mark.parametrize("observer", [True, "print", 3])
def test_invalid_observer(make_reader: MakeReader, observer: object) -> None:
    with pytest.raises(ReadError) as caught:
        make_reader(on_request=observer)
    assert caught.value.kind == "invalid"
    assert "on_request" in str(caught.value)


def test_budget_refuses_the_read_that_would_exceed_it(
    make_reader: MakeReader, notion: FakeNotion, clock: FakeClock
) -> None:
    notion.add("GET", PAGE_PATH, ok(page()), ok(page()))
    reader = make_reader(request_budget=2, min_interval_seconds=1)
    reader.get_page(PAGE_ID)
    reader.get_page(PAGE_ID)
    with pytest.raises(ReadError) as caught:
        reader.get_page(PAGE_ID)
    assert caught.value.kind == "fatal"
    assert "budget" in str(caught.value)
    assert caught.value.__context__ is None
    assert len(notion.requests) == 2
    # Nothing waited for a request that was never going to be sent.
    assert clock.sleeps == [1]
    assert reader.counters.refused == 1 and reader.counters.attempts == 2


def test_budget_stops_retries_with_the_last_failure(
    make_reader: MakeReader, notion: FakeNotion, clock: FakeClock
) -> None:
    notion.add("GET", PAGE_PATH, limited("3"), limited("4"))
    reader = make_reader(request_budget=1, max_attempts=5)
    with pytest.raises(ReadError) as caught:
        reader.get_page(PAGE_ID)
    assert caught.value.kind == "limited" and caught.value.retry_after == 3
    assert caught.value.__notes__ == ["Not retried: the request budget is used up."]
    assert not clock.sleeps and len(notion.requests) == 1
    assert reader.counters.refused == 1


def test_write_budget_refusal_is_not_sent(notion: FakeNotion) -> None:
    notion.add("POST", "/v1/pages", ok(page()))
    with open_writer(token=TOKEN, request_budget=1) as writer:
        writer.create_page(parent={"page_id": PAGE_ID}, raw_properties={})
        with pytest.raises(WriteError) as caught:
            writer.create_page(parent={"page_id": PAGE_ID}, raw_properties={})
        assert writer.counters.refused == 1
    assert (caught.value.kind, caught.value.outcome) == ("fatal", "not_sent")
    assert caught.value.__context__ is None
    assert len(notion.requests) == 1


def test_write_events_and_counters(notion: FakeNotion) -> None:
    events: list[RequestEvent] = []
    notion.add("POST", "/v1/pages", limited("7"))
    with open_writer(token=TOKEN, on_request=events.append) as writer:
        with pytest.raises(WriteError) as caught:
            writer.create_page(parent={"page_id": PAGE_ID}, raw_properties={})
        counters = writer.counters
    assert caught.value.outcome == "rejected"
    assert events == [RequestEvent("pages.create", "POST", 429, 0.0, 1, True, 7.0)]
    assert counters.attempts == 1 and dict(counters.failed) == {"limited": 1}
    assert len(notion.requests) == 1


def test_upload_requests_each_get_an_event(notion: FakeNotion) -> None:
    events: list[RequestEvent] = []
    pending = {"object": "file_upload", "id": BLOCK_ID, "status": "pending"}
    uploaded = dict(pending, status="uploaded", content_length=1)
    notion.add("POST", "/v1/file_uploads", ok(pending))
    notion.add("POST", f"/v1/file_uploads/{BLOCK_ID}/send", ok(uploaded))
    with open_writer(token=TOKEN, on_request=events.append) as writer:
        writer.upload_file(BytesIO(b"x"), filename="a.png", content_type="image/png")
    assert [(e.endpoint, e.method, e.status) for e in events] == [
        ("file_uploads.create", "POST", 200),
        ("file_uploads.send", "POST", 200),
    ]


def test_an_observer_failure_does_not_mask_a_write_outcome(
    notion: FakeNotion,
) -> None:
    def broken(event: RequestEvent) -> None:
        raise ValueError(PROVIDER_TEXT)

    notion.add("POST", "/v1/pages", httpx.ReadTimeout(TOKEN))
    with open_writer(token=TOKEN, on_request=broken) as writer:
        with pytest.raises(WriteError) as caught:
            writer.create_page(parent={"page_id": PAGE_ID}, raw_properties={})
        assert writer.counters.observer_errors == 1
    assert (caught.value.kind, caught.value.outcome) == ("transient", "unknown")
    assert caught.value.__context__ is None


def test_a_failing_clock_with_an_observer_still_sends_once(
    notion: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = iter([RuntimeError(TOKEN)])

    def monotonic() -> float:
        failure = next(calls, None)
        if failure is not None:
            raise failure
        return 5.0

    runtime = _reader._Runtime(
        transport=httpx.MockTransport(notion.handler), monotonic=monotonic
    )
    monkeypatch.setattr(_reader, "_runtime", lambda: runtime)
    events: list[RequestEvent] = []
    notion.add("GET", PAGE_PATH, ok(page()))
    with open_reader(token=TOKEN, on_request=events.append) as reader:
        assert reader.get_page(PAGE_ID) == page()
    # The start time was unreadable, so the duration is reported as 0.
    assert [e.duration_seconds for e in events] == [0.0]
    assert len(notion.requests) == 1


def test_open_reader_keeps_its_existing_arguments() -> None:
    params = inspect.signature(open_reader).parameters
    assert {name: p.default for name, p in params.items()} == {
        "token": inspect.Parameter.empty,
        "notion_version": "2025-09-03",
        "timeout_seconds": 30.0,
        "max_attempts": 1,
        "min_interval_seconds": 0.0,
        "trust_env": False,
        "on_request": None,
        "request_budget": None,
        "shared_pacer": None,
    }
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in params.values())


def test_bulk_with_an_observer(notion: FakeNotion) -> None:
    events: list[RequestEvent] = []
    parent = {"data_source_id": DATA_SOURCE_ID}
    notion.add("POST", "/v1/pages", ok(page() | {"parent": parent}), limited("5"))
    items = [Create(key, parent, {"private": {"checkbox": True}}) for key in "abc"]
    with open_writer(
        token=TOKEN, min_interval_seconds=0.5, on_request=events.append
    ) as writer:
        report = prepare(writer, items).run(checkpoint=lambda result: True)
        hooks = writer._session._http.event_hooks
        # Bulk removed its own hook and left the observer's in place.
        assert len(hooks["response"]) == 1 and len(hooks["request"]) == 1
    assert report.stop_reason == "limited"
    assert [(e.endpoint, e.status, e.rate_limited) for e in events] == [
        ("pages.create", 200, False),
        ("pages.create", 429, True),
    ]
