"""Opening, closing, and what happens to work in progress."""

import logging
import traceback
from collections.abc import Callable
from typing import Any, ClassVar

import httpx
import pytest

from notion_core import Reader, ReadError, _reader, open_reader
from notion_core.writes import WriteError, open_writer
from tests.conftest import MakeReader
from tests.fake_notion import (
    BLOCK_ID,
    DATA_SOURCE_ID,
    DATABASE_ID,
    PAGE_ID,
    TOKEN,
    FakeClock,
    FakeNotion,
    block,
    error,
    listing,
    ok,
    page,
)


@pytest.mark.usefixtures("make_reader")
@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_interrupted_stream(notion, monkeypatch, version):
    monkeypatch.setattr("notion_core._uploads._SINGLE", 4)
    monkeypatch.setattr("notion_core._uploads._PART", 2)
    pending = {"object": "file_upload", "id": BLOCK_ID, "status": "pending"}
    notion.add("POST", "/v1/file_uploads", ok(pending))
    notion.add("POST", f"/v1/file_uploads/{BLOCK_ID}/send", ok(pending))

    class Stream:
        closed = False
        reads = 0

        def read(self, n):
            self.reads += 1
            if self.reads > 1:
                raise OSError(TOKEN)
            return b"ab"

        def close(self):
            self.closed = True

    source = Stream()
    with (
        open_writer(token=TOKEN, notion_version=version) as w,
        pytest.raises(WriteError) as exc,
    ):
        w.upload_file(source, filename="a.png", content_type="image/png", size=5)
    e = exc.value
    assert (e.kind, e.outcome, e.stage, e.upload_id, e.part_number) == (
        "invalid",
        "not_sent",
        "read",
        BLOCK_ID,
        2,
    )
    assert e.__context__ is None and not source.closed
    assert len(notion.requests) == 2
    with pytest.raises(WriteError) as exc:
        w.upload_file(source, filename="a.png", content_type="image/png", size=5)
    assert exc.value.kind == "closed" and source.reads == 2


CHILDREN = f"/v1/blocks/{BLOCK_ID}/children"


@pytest.mark.usefixtures("make_reader")
def test_closed_provisioning_writer(notion):
    with open_writer(token=TOKEN) as w:
        for name in ("get_view", "iter_views", "iter_templates"):
            assert not hasattr(w, name)
    for call in (
        lambda: w.create_database(
            parent_page_id=PAGE_ID, title="", initial_data_source={}
        ),
        lambda: w.create_view(
            database_id=DATABASE_ID, data_source_id=DATA_SOURCE_ID, raw_view={}
        ),
        lambda: w.create_linked_view(
            parent_page_id=PAGE_ID, data_source_id=DATA_SOURCE_ID, raw_view={}
        ),
        lambda: w.update_view(BLOCK_ID, raw_changes={}),
        lambda: w.update_schema(
            DATA_SOURCE_ID, expected=None, additions={}, updates={}
        ),
    ):
        with pytest.raises(WriteError) as exc:
            call()
        assert (exc.value.kind, exc.value.outcome) == ("closed", "not_sent")
    assert not notion.requests


ALL_READS = {
    "get_schema": lambda r: r.get_schema(DATA_SOURCE_ID),
    "iter_templates": lambda r: r.iter_templates(DATA_SOURCE_ID),
    "iter_views": lambda r: r.iter_views(DATABASE_ID),
    "get_view": lambda r: r.get_view(BLOCK_ID),
    "get_database": lambda r: r.get_database(DATABASE_ID),
    "get_data_source": lambda r: r.get_data_source(DATA_SOURCE_ID),
    "get_page": lambda r: r.get_page(PAGE_ID),
    "get_block": lambda r: r.get_block(BLOCK_ID),
    "get_file_upload": lambda r: r.get_file_upload(BLOCK_ID),
    "get_document": lambda r: r.get_document(PAGE_ID),
    "query_pages": lambda r: r.query_pages(DATA_SOURCE_ID),
    "iter_block_children": lambda r: r.iter_block_children(BLOCK_ID),
    "iter_property_items": lambda r: r.iter_property_items(PAGE_ID, "title"),
    "enter": lambda r: r.__enter__(),
}


def test_reader_schema_uses_requested_uuid(make_reader, notion):
    class SourceID(str):
        def replace(self, *args, **kwargs):
            return PAGE_ID.replace("-", "")

        def lower(self):
            return PAGE_ID

    source = {"object": "data_source", "id": DATA_SOURCE_ID, "properties": {}}
    path = f"/v1/data_sources/{DATA_SOURCE_ID}"
    notion.add("GET", path, ok(source), ok(source))
    reader = make_reader()
    reader.get_schema(DATA_SOURCE_ID)
    reader.get_schema(SourceID(DATA_SOURCE_ID))


def test_document_uses_checked_uuid(make_reader, notion):
    class PageID(str):
        def replace(self, *args, **kwargs):
            return BLOCK_ID.replace("-", "")

    item = {
        "object": "page",
        "id": PAGE_ID,
        "properties": {},
        "last_edited_time": "2026-12-01T00:00:00.000Z",
        "archived": False,
        "in_trash": False,
    }
    notion.add("GET", f"/v1/pages/{PAGE_ID}", ok(item), ok(item))
    notion.add("GET", f"/v1/blocks/{PAGE_ID}/children", ok(listing([])))
    assert make_reader().get_document(PageID(PAGE_ID)).page_id == PAGE_ID


def test_reader_property_path_uses_checked_spelling(make_reader, notion):
    class PropertyID(str):
        def __format__(self, spec):
            return "other"

    path = f"/v1/pages/{PAGE_ID}/properties/"
    notion.add("GET", path + "title", ok(listing([])))
    notion.add("GET", path + "other", ok(listing([])))
    assert not list(make_reader().iter_property_items(PAGE_ID, PropertyID("title")))
    assert notion.requests[0].url.path == path + "title"


class RecordingClient(httpx.Client):
    """An httpx client that records itself; closing it can be made to fail."""

    built: ClassVar[list["RecordingClient"]] = []
    close_error: ClassVar[BaseException | None] = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        RecordingClient.built.append(self)
        super().__init__(*args, **kwargs)

    def close(self) -> None:
        super().close()
        if self.close_error is not None:
            raise self.close_error


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> type[RecordingClient]:
    monkeypatch.setattr(RecordingClient, "built", [])
    monkeypatch.setattr(RecordingClient, "close_error", None)
    monkeypatch.setattr(httpx, "Client", RecordingClient)
    return RecordingClient


def raiser(error: BaseException) -> Callable[..., Any]:
    def fail(*args: Any, **kwargs: Any) -> Any:
        raise error

    return fail


def assert_safe_fatal(err: ReadError, *names: str) -> None:
    assert err.kind == "fatal"
    for name in names:
        assert name in str(err)
    for text in (str(err), repr(err), "".join(traceback.format_exception(err))):
        assert TOKEN not in text
    assert err.__cause__ is None
    assert err.__context__ is None


def test_close_is_idempotent_and_closes_the_http_client(
    make_reader: MakeReader, http: type[RecordingClient]
) -> None:
    reader = make_reader()
    reader.close()
    reader.close()
    (client,) = http.built
    assert client.is_closed


def test_the_context_manager_returns_the_reader_and_closes(
    make_reader: MakeReader, http: type[RecordingClient]
) -> None:
    reader = make_reader()
    with reader as entered:
        assert entered is reader
        assert not http.built[0].is_closed
    assert http.built[0].is_closed


@pytest.mark.parametrize("read", ALL_READS.values(), ids=ALL_READS.keys())
def test_any_use_after_close_is_closed(
    make_reader: MakeReader, notion: FakeNotion, read: Callable[[Reader], object]
) -> None:
    reader = make_reader()
    reader.close()
    with pytest.raises(ReadError) as caught:
        read(reader)
    assert caught.value.kind == "closed"
    assert notion.requests == []


@pytest.mark.parametrize(
    "items", [[block(1), block(2)], [block(1)]], ids=["mid-batch", "between-batches"]
)
def test_closing_while_iterating_stops_the_next_advance(
    make_reader: MakeReader, notion: FakeNotion, items: list[Any]
) -> None:
    notion.add("GET", CHILDREN, ok(listing(items, next_cursor="c1")))
    reader = make_reader()
    children = reader.iter_block_children(BLOCK_ID)
    assert next(children) == block(1)
    reader.close()
    with pytest.raises(ReadError) as caught:
        next(children)
    assert caught.value.kind == "closed"
    assert len(notion.requests) == 1


def test_closing_after_a_single_property_item_stops_the_next_advance(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    # A property that is not paginated answers with one property_item, not a
    # list; its iterator must behave like the list case on close.
    item = {"object": "property_item", "type": "number", "number": 3}
    notion.add("GET", f"/v1/pages/{PAGE_ID}/properties/title", ok(item))
    reader = make_reader()
    items = reader.iter_property_items(PAGE_ID, "title")
    assert next(items) == item
    reader.close()
    with pytest.raises(ReadError) as caught:
        next(items)
    assert caught.value.kind == "closed"
    assert len(notion.requests) == 1


def test_closing_before_the_first_advance(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    reader = make_reader()
    pages = reader.query_pages(DATA_SOURCE_ID)
    reader.close()
    with pytest.raises(ReadError) as caught:
        next(pages)
    assert caught.value.kind == "closed"
    assert notion.requests == []


@pytest.mark.parametrize("finish", ["close", "abandon"])
def test_finishing_an_iterator_early_leaves_the_reader_open(
    make_reader: MakeReader, notion: FakeNotion, finish: str
) -> None:
    notion.add("GET", CHILDREN, ok(listing([block(1)], next_cursor="c1")))
    notion.add("GET", f"/v1/pages/{PAGE_ID}", ok(page()))
    reader = make_reader()
    children = reader.iter_block_children(BLOCK_ID)
    next(children)
    if finish == "close":
        # Typed as an Iterator; a caller may still close the generator it is.
        children.close()  # type: ignore[attr-defined]
    del children
    assert reader.get_page(PAGE_ID) == page()


@pytest.mark.parametrize("http_fails", [False, True], ids=["sdk", "sdk-and-http"])
def test_a_failing_close_does_not_mask_the_body_error(
    make_reader: MakeReader,
    http: type[RecordingClient],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    http_fails: bool,
) -> None:
    reader = make_reader()
    monkeypatch.setattr(reader._sdk, "close", raiser(RuntimeError(TOKEN)))
    if http_fails:
        http.close_error = OSError(TOKEN)
    with pytest.raises(ValueError, match="body") as caught, reader:
        raise ValueError("body")
    assert http.built[0].is_closed
    assert "Closing the Notion reader failed" in caplog.text
    assert TOKEN not in caplog.text
    assert caught.value.__context__ is None


@pytest.mark.parametrize("http_fails", [False, True], ids=["sdk", "sdk-and-http"])
@pytest.mark.parametrize("how", ["with", "close"])
def test_a_failing_close_raises_one_sanitized_error(
    make_reader: MakeReader,
    http: type[RecordingClient],
    monkeypatch: pytest.MonkeyPatch,
    http_fails: bool,
    how: str,
) -> None:
    reader = make_reader()
    monkeypatch.setattr(reader._sdk, "close", raiser(RuntimeError(TOKEN)))
    if http_fails:
        http.close_error = OSError(TOKEN)
    with pytest.raises(ReadError) as caught:
        if how == "with":
            with reader:
                pass
        else:
            reader.close()
    assert_safe_fatal(
        caught.value, "RuntimeError", *(["OSError"] if http_fails else [])
    )
    assert http.built[0].is_closed
    reader.close()


def test_an_interrupt_while_closing_propagates_and_still_closes_http(
    make_reader: MakeReader,
    http: type[RecordingClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = make_reader()
    monkeypatch.setattr(reader._sdk, "close", raiser(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        reader.close()
    assert http.built[0].is_closed


def test_a_failing_http_client_constructor_is_sanitized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # httpx reads certificate files named in the environment when trust_env
    # is on; its error could quote a path or setting.
    monkeypatch.setattr(httpx, "Client", raiser(RuntimeError(TOKEN)))
    with pytest.raises(ReadError) as caught:
        open_reader(token=TOKEN, trust_env=True)
    assert_safe_fatal(caught.value, "RuntimeError")


@pytest.mark.parametrize(
    "cleanup_fails", [False, True], ids=["cleanup-ok", "cleanup-fails"]
)
@pytest.mark.parametrize("failure", [RuntimeError(TOKEN), KeyboardInterrupt()])
def test_a_failing_sdk_constructor_closes_the_http_client(
    http: type[RecordingClient],
    monkeypatch: pytest.MonkeyPatch,
    failure: BaseException,
    cleanup_fails: bool,
) -> None:
    # The construction failure stays the one reported: an interruption is
    # re-raised, and an ordinary failure names the cleanup failure after it.
    monkeypatch.setattr(_reader, "Client", raiser(failure))
    if cleanup_fails:
        http.close_error = OSError(TOKEN)
    interrupted = isinstance(failure, KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt if interrupted else ReadError) as caught:
        open_reader(token=TOKEN)
    (client,) = http.built
    assert client.is_closed
    if isinstance(caught.value, ReadError):
        assert_safe_fatal(caught.value, "RuntimeError")
        message = str(caught.value)
        if cleanup_fails:
            assert message.index("RuntimeError") < message.index("OSError")


@pytest.mark.parametrize("iterate", [False, True], ids=["get", "iterate"])
def test_keyboard_interrupt_during_backoff_propagates_and_closes(
    make_reader: MakeReader,
    notion: FakeNotion,
    clock: FakeClock,
    http: type[RecordingClient],
    iterate: bool,
) -> None:
    clock.interrupt_on_sleep = True
    reader = make_reader(max_attempts=3)
    seen: list[Any] = []
    if iterate:
        first = ok(listing([block(1)], next_cursor="c1"))
        notion.add("GET", CHILDREN, first, error(429, "rate_limited"))
        with pytest.raises(KeyboardInterrupt), reader:
            seen.extend(reader.iter_block_children(BLOCK_ID))
        assert seen == [block(1)]
    else:
        notion.add("GET", f"/v1/pages/{PAGE_ID}", error(503, "service_unavailable"))
        with pytest.raises(KeyboardInterrupt), reader:
            reader.get_page(PAGE_ID)
    assert http.built[0].is_closed
    assert len(notion.requests) == len(seen) + 1


def test_close_logs_nothing_when_it_succeeds(
    make_reader: MakeReader, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ValueError), make_reader():
        raise ValueError("body")
    assert caplog.records == []
