"""One session for reads and writes: one connection, pacing and counters."""

import inspect

import httpx
import pytest

from notion_core import Reader, ReadError, RequestEvent, _reader
from notion_core.writes import Session, WriteError, Writer, open_session
from tests import test_schema_updates as schema
from tests.fake_notion import (
    PAGE_ID,
    TOKEN,
    FakeClock,
    FakeNotion,
    error,
    ok,
    page,
)

PAGE_PATH = f"/v1/pages/{PAGE_ID}"


@pytest.fixture(autouse=True)
def wire(notion: FakeNotion, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = clock.runtime(httpx.MockTransport(notion.handler))
    monkeypatch.setattr(_reader, "_runtime", lambda: runtime)


def test_reader_and_writer_share_one_client_pacing_and_counters(
    notion: FakeNotion, clock: FakeClock
) -> None:
    events: list[RequestEvent] = []
    notion.add("GET", PAGE_PATH, ok(page()))
    notion.add("POST", "/v1/pages", ok(page()))
    notion.add("PATCH", PAGE_PATH, ok({"object": "page", "id": PAGE_ID}))
    with open_session(
        token=TOKEN, min_interval_seconds=2, on_request=events.append
    ) as session:
        assert isinstance(session, Session)
        reader, writer = session.reader, session.writer
        assert isinstance(reader, Reader) and isinstance(writer, Writer)
        assert writer._session._sdk is reader._sdk
        assert writer._session._http is reader._http
        reader.get_page(PAGE_ID)
        writer.create_page(parent={"page_id": PAGE_ID}, raw_properties={})
        writer.update_page_properties(PAGE_ID, raw_properties={"x": {"number": 1}})
        # The interval applies across the reader and the writer.
        assert clock.sleeps == [2, 2]
        assert session.counters == reader.counters == writer.counters
        assert session.counters.attempts == 3
        assert session.counters.waited_seconds == 4
    assert [e.endpoint for e in events] == [
        "pages.retrieve",
        "pages.create",
        "pages.update",
    ]


def test_writes_stay_single_attempt_in_a_retrying_session(
    notion: FakeNotion, clock: FakeClock
) -> None:
    limited = error(429, "rate_limited", headers={"Retry-After": "1"})
    notion.add("GET", PAGE_PATH, limited, ok(page()))
    notion.add("POST", "/v1/pages", limited)
    with open_session(token=TOKEN, max_attempts=3) as session:
        session.reader.get_page(PAGE_ID)
        with pytest.raises(WriteError) as caught:
            session.writer.create_page(parent={"page_id": PAGE_ID}, raw_properties={})
    assert caught.value.outcome == "rejected"
    assert [r.method for r in notion.requests] == ["GET", "GET", "POST"]
    assert clock.sleeps == [1]


def test_writer_reads_inside_a_write_are_not_retried(notion: FakeNotion) -> None:
    # update_schema reads the schema first; in a session those reads use the
    # writer's single attempt, not the reader's max_attempts.
    notion.add("GET", schema.PATH, error(503, "service_unavailable"))
    with open_session(token=TOKEN, max_attempts=3) as session:
        with pytest.raises(WriteError) as caught:
            schema.change(session.writer)
    assert caught.value.outcome == "not_sent"
    assert len(notion.requests) == 1


@pytest.mark.parametrize("closer", ["session", "reader", "writer"])
def test_closed_together(notion: FakeNotion, closer: str) -> None:
    session = open_session(token=TOKEN)
    getattr(session, closer).close() if closer != "session" else session.close()
    with pytest.raises(ReadError) as read:
        session.reader.get_page(PAGE_ID)
    assert read.value.kind == "closed"
    with pytest.raises(WriteError) as write:
        session.writer.create_page(parent={"page_id": PAGE_ID}, raw_properties={})
    assert write.value.kind == "closed" and write.value.outcome == "not_sent"
    assert session.reader._http.is_closed
    session.close()
    assert not notion.requests


def test_a_failing_body_still_closes(notion: FakeNotion) -> None:
    with pytest.raises(RuntimeError):
        with open_session(token=TOKEN) as session:
            raise RuntimeError
    assert session.reader._http.is_closed
    assert repr(session) == "<Session closed>"


def test_closing_failure_is_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    session = open_session(token=TOKEN)

    def fail() -> None:
        raise OSError(TOKEN)

    monkeypatch.setattr(session.reader._http, "close", fail)
    with pytest.raises(ReadError) as caught:
        session.close()
    assert caught.value.kind == "fatal" and TOKEN not in str(caught.value)
    # A failure to close after an error in the block does not replace it.
    other = open_session(token=TOKEN)
    monkeypatch.setattr(other.reader._http, "close", fail)
    with pytest.raises(KeyError):
        with other:
            raise KeyError


def test_invalid_options_are_read_errors() -> None:
    with pytest.raises(ReadError) as caught:
        open_session(token=TOKEN, max_attempts=0)
    assert caught.value.kind == "invalid"


def test_open_session_signature() -> None:
    params = inspect.signature(open_session).parameters
    assert list(params) == [
        "token",
        "notion_version",
        "timeout_seconds",
        "max_attempts",
        "min_interval_seconds",
        "on_request",
        "request_budget",
        "shared_pacer",
    ]
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in params.values())
    assert {n for n in dir(Session) if not n.startswith("_")} == {
        "reader",
        "writer",
        "counters",
        "close",
    }
