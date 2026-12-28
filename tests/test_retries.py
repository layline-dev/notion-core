"""Retries, Retry-After, backoff and pacing. Nothing here really sleeps."""

import random
import time
import traceback
from datetime import UTC

import httpx
import pytest

from notion_core import ReadError, _reader, _sending
from tests.conftest import MakeReader
from tests.fake_notion import (
    BLOCK_ID,
    DATA_SOURCE_ID,
    PAGE_ID,
    PROVIDER_TEXT,
    TOKEN,
    FakeClock,
    FakeNotion,
    block,
    error,
    listing,
    ok,
    page,
)

PAGE_PATH = f"/v1/pages/{PAGE_ID}"


def test_open_reader_uses_the_real_clocks_and_transport_by_default() -> None:
    # `_runtime()` is what open_reader builds every reader with, and the one
    # seam tests replace; by default it is the outside world. Checked by
    # identity, so this test never sleeps.
    runtime = _reader._runtime()
    assert runtime.transport is None
    assert runtime.sleep is time.sleep
    assert runtime.monotonic is time.monotonic
    assert runtime.random is random.random
    assert runtime.now().tzinfo is UTC


def test_one_attempt_by_default(make_reader: MakeReader, notion: FakeNotion) -> None:
    notion.add("GET", PAGE_PATH, error(503, "service_unavailable"))
    with pytest.raises(ReadError) as caught:
        make_reader().get_page(PAGE_ID)
    assert caught.value.kind == "transient"
    assert len(notion.requests) == 1


def test_the_sdk_never_retries_on_its_own(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    # The SDK would retry a 429 by itself, sleeping for real. With its retries
    # off, one attempt means exactly one request.
    rate_limited = (
        error(429, "rate_limited", headers={"Retry-After": "0"}) for _ in range(3)
    )
    notion.add("GET", PAGE_PATH, *rate_limited)
    with pytest.raises(ReadError):
        make_reader(max_attempts=1).get_page(PAGE_ID)
    assert len(notion.requests) == 1


def test_a_retry_that_succeeds_returns_the_result(
    make_reader: MakeReader, notion: FakeNotion, clock: FakeClock
) -> None:
    notion.add("GET", PAGE_PATH, error(500, "internal_server_error"), ok(page()))
    assert make_reader(max_attempts=2).get_page(PAGE_ID) == page()
    assert len(notion.requests) == 2
    assert clock.sleeps == [0.5]


def test_the_data_source_query_is_a_read_and_is_retried(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    path = f"/v1/data_sources/{DATA_SOURCE_ID}/query"
    notion.add("POST", path, error(503, "service_unavailable"), ok(listing([page()])))
    assert list(make_reader(max_attempts=2).query_pages(DATA_SOURCE_ID)) == [page()]
    assert len(notion.requests) == 2
    assert notion.body(0) == notion.body(1) == {}


def test_retries_on_a_later_page_resend_the_same_cursor(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    path = f"/v1/blocks/{BLOCK_ID}/children"
    notion.add(
        "GET",
        path,
        ok(listing([block(1)], next_cursor="cursor-1")),
        error(429, "rate_limited"),
        ok(listing([block(2)])),
    )
    blocks = list(make_reader(max_attempts=2).iter_block_children(BLOCK_ID))
    assert blocks == [block(1), block(2)]
    cursors = [r.url.params.get("start_cursor") for r in notion.requests]
    assert cursors == [None, "cursor-1", "cursor-1"]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("7", 7.0),
        ("0", 0.0),
        ("1.5", 1.5),
        (" 3 ", 3.0),
        # The fake wall clock reads 2026-01-02 03:04:05 UTC.
        ("Fri, 02 Jan 2026 03:04:15 GMT", 10.0),
        ("Fri, 02 Jan 2026 03:04:15 -0000", 10.0),
        ("Fri, 02 Jan 2026 05:04:15 +0200", 10.0),
        ("Fri, 02 Jan 2026 03:04:00 GMT", 0.0),
        ("30", 30.0),
        ("30.0", 30.0),
        ("Fri, 02 Jan 2026 03:04:35 GMT", 30.0),
    ],
)
def test_retry_after_is_honoured(
    make_reader: MakeReader,
    notion: FakeNotion,
    clock: FakeClock,
    header: str,
    expected: float,
) -> None:
    notion.add(
        "GET",
        PAGE_PATH,
        error(429, "rate_limited", headers={"Retry-After": header}),
        ok(page()),
    )
    make_reader(max_attempts=2).get_page(PAGE_ID)
    assert clock.sleeps == [expected]


@pytest.mark.parametrize(
    ("header", "reported", "status"),
    [
        ("30.5", 30.5, 429),
        ("31", 31.0, 429),
        ("3600", 3600.0, 429),
        ("1" + "0" * 308, 1e308, 429),
        # Finite, but no float can hold it.
        ("9" * 400, None, 429),
        # The fake wall clock reads 2026-01-02 03:04:05 UTC.
        ("Fri, 02 Jan 2026 03:04:36 GMT", 31.0, 429),
        ("Fri, 31 Dec 9999 23:59:59 GMT", 251_634_977_754.0, 429),
        ("31", 31.0, 503),
    ],
)
def test_retry_after_beyond_30_seconds_is_not_waited_for(
    make_reader: MakeReader,
    notion: FakeNotion,
    clock: FakeClock,
    header: str,
    reported: float | None,
    status: int,
) -> None:
    # Retrying sooner than Notion asked would be wrong, and waiting longer
    # than 30 seconds blocks the caller's thread; the caller gets the error,
    # with retry_after, and decides when to try again.
    notion.add(
        "GET",
        PAGE_PATH,
        error(status, headers={"Retry-After": header}),
        ok(page()),
    )
    with pytest.raises(ReadError) as caught:
        make_reader(max_attempts=5).get_page(PAGE_ID)
    assert caught.value.kind == ("limited" if status == 429 else "transient")
    assert caught.value.retry_after == reported
    assert len(notion.requests) == 1
    assert clock.sleeps == []


@pytest.mark.parametrize(
    "header",
    [
        "-1",
        "inf",
        "nan",
        "Infinity",
        "soon",
        "",
        "1e3",
        "1e308",
        "0x10",
        # Arabic-Indic digits, as UTF-8 bytes: not ASCII seconds.
        "\u0661\u0662".encode(),
        "Fri, 99",
        "Fri, 32 Jan 2026 03:04:15 GMT",
        "Fri, 02 Jan 99999 03:04:15 GMT",
    ],
)
def test_unusable_retry_after_falls_back_to_backoff(
    make_reader: MakeReader,
    notion: FakeNotion,
    clock: FakeClock,
    header: str | bytes,
) -> None:
    notion.add(
        "GET",
        PAGE_PATH,
        error(429, "rate_limited", headers={"Retry-After": header}),
        ok(page()),
    )
    make_reader(max_attempts=2).get_page(PAGE_ID)
    assert clock.sleeps == [0.5]


# HTTP dates whose fields overflow the date parser. Depending on the Python
# version the parser raises OverflowError or ValueError; both mean "unusable".
HUGE_DATES = [
    "Fri, 02 Jan 999999999999999999999999 03:04:15 GMT",
    "Fri, 02 Jan 2026 03:04:15 +99999999999999999999",
]


@pytest.mark.parametrize("header", HUGE_DATES, ids=["year", "zone"])
def test_an_overflowing_retry_after_date_falls_back_to_backoff(
    make_reader: MakeReader, notion: FakeNotion, clock: FakeClock, header: str
) -> None:
    notion.add(
        "GET",
        PAGE_PATH,
        error(429, "rate_limited", headers={"Retry-After": header}),
        ok(page()),
    )
    assert make_reader(max_attempts=2).get_page(PAGE_ID) == page()
    assert clock.sleeps == [0.5]


@pytest.mark.parametrize("header", HUGE_DATES, ids=["year", "zone"])
def test_an_overflowing_retry_after_date_still_gives_a_clean_read_error(
    make_reader: MakeReader, notion: FakeNotion, header: str
) -> None:
    notion.add(
        "GET",
        PAGE_PATH,
        error(429, "rate_limited", headers={"Retry-After": header}),
    )
    with pytest.raises(ReadError) as caught:
        make_reader().get_page(PAGE_ID)
    err = caught.value
    assert (err.kind, err.status, err.code, err.retry_after) == (
        "limited",
        429,
        "rate_limited",
        None,
    )
    # The parser fails while the SDK error is being handled; that error
    # carries Notion's message text and must not be reachable.
    assert err.__cause__ is None
    assert err.__context__ is None
    text = "".join(traceback.format_exception(err))
    assert TOKEN not in text
    assert PROVIDER_TEXT not in text


def test_a_decoding_error_is_retried_and_can_succeed(
    make_reader: MakeReader, notion: FakeNotion, clock: FakeClock
) -> None:
    notion.add("GET", PAGE_PATH, httpx.DecodingError(PROVIDER_TEXT), ok(page()))
    assert make_reader(max_attempts=2).get_page(PAGE_ID) == page()
    assert len(notion.requests) == 2
    assert clock.sleeps == [0.5]


@pytest.mark.parametrize(
    ("attempt", "cap"), [(1, 1.0), (2, 2.0), (5, 16.0), (6, 30.0), (1_100, 30.0)]
)
def test_the_backoff_cap_doubles_to_30_seconds_and_never_overflows(
    attempt: int, cap: float
) -> None:
    # 2.0 ** 1099 would overflow a float; the exponent is capped first.
    assert _sending.backoff_cap(attempt) == cap


def test_retry_after_is_reported_on_the_error(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    notion.add(
        "GET",
        PAGE_PATH,
        error(503, "service_unavailable", headers={"Retry-After": "4"}),
    )
    with pytest.raises(ReadError) as caught:
        make_reader().get_page(PAGE_ID)
    assert caught.value.retry_after == 4.0


def test_backoff_is_full_jitter_capped_at_30_seconds(
    make_reader: MakeReader, notion: FakeNotion, clock: FakeClock
) -> None:
    clock.jitter = 0.999
    notion.add(
        "GET", PAGE_PATH, *(error(500, "internal_server_error") for _ in range(8))
    )
    with pytest.raises(ReadError):
        make_reader(max_attempts=8).get_page(PAGE_ID)
    caps = [1, 2, 4, 8, 16, 30, 30]
    assert clock.sleeps == pytest.approx([cap * 0.999 for cap in caps])
    assert len(notion.requests) == 8


def test_backoff_can_be_zero(
    make_reader: MakeReader, notion: FakeNotion, clock: FakeClock
) -> None:
    clock.jitter = 0.0
    notion.add("GET", PAGE_PATH, error(500, "internal_server_error"), ok(page()))
    make_reader(max_attempts=2).get_page(PAGE_ID)
    assert clock.sleeps == [0.0]


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, "validation_error"),
        (401, "unauthorized"),
        (403, "restricted_resource"),
        (404, "object_not_found"),
        (429, "public_api_request_blocked"),
        (400, "invalid_request"),
    ],
)
def test_final_kinds_are_never_retried(
    make_reader: MakeReader,
    notion: FakeNotion,
    clock: FakeClock,
    status: int,
    code: str,
) -> None:
    notion.add("GET", PAGE_PATH, *(error(status, code) for _ in range(5)))
    with pytest.raises(ReadError):
        make_reader(max_attempts=5).get_page(PAGE_ID)
    assert len(notion.requests) == 1
    assert clock.sleeps == []


def test_pacing_spaces_requests_across_methods(
    make_reader: MakeReader, notion: FakeNotion, clock: FakeClock
) -> None:
    notion.add("GET", PAGE_PATH, ok(page()), ok(page()))
    notion.add(
        "GET",
        f"/v1/blocks/{BLOCK_ID}/children",
        ok(listing([block(1)], next_cursor="c1")),
        ok(listing([block(2)])),
    )
    reader = make_reader(min_interval_seconds=0.4)
    reader.get_page(PAGE_ID)
    assert clock.sleeps == []
    reader.get_page(PAGE_ID)
    list(reader.iter_block_children(BLOCK_ID))
    assert clock.sleeps == pytest.approx([0.4, 0.4, 0.4])


def test_pacing_counts_time_already_passed(
    make_reader: MakeReader, notion: FakeNotion, clock: FakeClock
) -> None:
    notion.add("GET", PAGE_PATH, ok(page()), ok(page()), ok(page()))
    reader = make_reader(min_interval_seconds=1.0)
    reader.get_page(PAGE_ID)
    clock.now_monotonic += 0.75
    reader.get_page(PAGE_ID)
    clock.now_monotonic += 5
    reader.get_page(PAGE_ID)
    assert clock.sleeps == pytest.approx([0.25])


def test_pacing_applies_between_retries_too(
    make_reader: MakeReader, notion: FakeNotion, clock: FakeClock
) -> None:
    clock.jitter = 0.0
    notion.add("GET", PAGE_PATH, error(500, "internal_server_error"), ok(page()))
    make_reader(max_attempts=2, min_interval_seconds=0.5).get_page(PAGE_ID)
    assert clock.sleeps == pytest.approx([0.0, 0.5])


def test_no_pacing_by_default(
    make_reader: MakeReader, notion: FakeNotion, clock: FakeClock
) -> None:
    notion.add("GET", PAGE_PATH, ok(page()), ok(page()))
    reader = make_reader()
    reader.get_page(PAGE_ID)
    reader.get_page(PAGE_ID)
    assert clock.sleeps == []


def test_readers_do_not_share_pacing(
    make_reader: MakeReader, notion: FakeNotion, clock: FakeClock
) -> None:
    notion.add("GET", PAGE_PATH, ok(page()), ok(page()))
    make_reader(min_interval_seconds=1.0).get_page(PAGE_ID)
    make_reader(min_interval_seconds=1.0).get_page(PAGE_ID)
    assert clock.sleeps == []
