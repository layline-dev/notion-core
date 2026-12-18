"""Every failure becomes a `ReadError` with a stable kind and a safe message."""

import copy
import logging
import pickle
import re
import traceback
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from notion_core import ReadError, _failures
from tests.conftest import MakeReader
from tests.fake_notion import (
    PAGE_ID,
    PROVIDER_TEXT,
    TOKEN,
    FakeClock,
    FakeNotion,
    error,
    ok,
)

BLOCKED = "public_api_request_blocked"
SALT = f"{PROVIDER_TEXT} {TOKEN}"


def not_json(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"<html>" + SALT.encode())


def plain_502(request: httpx.Request) -> httpx.Response:
    return httpx.Response(502, content=SALT.encode())


Case = tuple[Callable[[], Any], str, int | None, str | None]

# (reply factory, kind, status, code). Each case is sent with up to three
# attempts; only "limited" and "transient" may use more than one.
CASES: dict[str, Case] = {
    "429": (lambda: error(429, "rate_limited"), "limited", 429, "rate_limited"),
    "529": (lambda: error(529), "limited", 529, None),
    "529-coded": (lambda: error(529, "rate_limited"), "limited", 529, "rate_limited"),
    "429-blocked": (
        lambda: error(
            429, "rate_limited", additional_data={"rate_limit_reason": BLOCKED}
        ),
        "blocked",
        429,
        "rate_limited",
    ),
    "529-blocked": (
        lambda: error(529, additional_data={"rate_limit_reason": BLOCKED}),
        "blocked",
        529,
        None,
    ),
    "403-blocked-code": (lambda: error(403, BLOCKED), "blocked", 403, BLOCKED),
    "503-blocked-code": (lambda: error(503, BLOCKED), "blocked", 503, BLOCKED),
    "409": (lambda: error(409, "conflict_error"), "transient", 409, "conflict_error"),
    "500": (
        lambda: error(500, "internal_server_error"),
        "transient",
        500,
        "internal_server_error",
    ),
    "502-not-json": (lambda: plain_502, "transient", 502, None),
    "503": (
        lambda: error(503, "service_unavailable"),
        "transient",
        503,
        "service_unavailable",
    ),
    "504": (lambda: error(504, "gateway_timeout"), "transient", 504, "gateway_timeout"),
    "connect-error": (
        lambda: httpx.ConnectError(SALT),
        "transient",
        None,
        None,
    ),
    "dropped-connection": (
        lambda: httpx.RemoteProtocolError(SALT),
        "transient",
        None,
        None,
    ),
    "read-timeout": (lambda: httpx.ReadTimeout(SALT), "transient", None, None),
    "connect-timeout": (lambda: httpx.ConnectTimeout(SALT), "transient", None, None),
    "unreadable-json": (lambda: not_json, "transient", None, None),
    "401": (lambda: error(401, "unauthorized"), "denied", 401, "unauthorized"),
    "403": (
        lambda: error(403, "restricted_resource"),
        "denied",
        403,
        "restricted_resource",
    ),
    "404": (lambda: error(404, "object_not_found"), "missing", 404, "object_not_found"),
    "400-validation": (
        lambda: error(400, "validation_error"),
        "invalid",
        400,
        "validation_error",
    ),
    "400-invalid-request": (
        lambda: error(400, "invalid_request"),
        "fatal",
        400,
        "invalid_request",
    ),
    "400-invalid-json": (
        lambda: error(400, "invalid_json"),
        "fatal",
        400,
        "invalid_json",
    ),
    "413": (lambda: error(413), "fatal", 413, None),
    "600-out-of-range": (lambda: error(600), "fatal", 600, None),
    "700-out-of-range": (
        lambda: error(700, "internal_server_error"),
        "fatal",
        700,
        "internal_server_error",
    ),
    "read-error": (lambda: httpx.ReadError(SALT), "transient", None, None),
    "write-error": (lambda: httpx.WriteError(SALT), "transient", None, None),
    "write-timeout": (lambda: httpx.WriteTimeout(SALT), "transient", None, None),
    "pool-timeout": (lambda: httpx.PoolTimeout(SALT), "transient", None, None),
    "local-protocol-error": (
        lambda: httpx.LocalProtocolError(SALT),
        "fatal",
        None,
        None,
    ),
    "unsupported-protocol": (
        lambda: httpx.UnsupportedProtocol(SALT),
        "fatal",
        None,
        None,
    ),
    "proxy-error": (lambda: httpx.ProxyError(SALT), "fatal", None, None),
    "decoding-error": (lambda: httpx.DecodingError(SALT), "transient", None, None),
    "invalid-url": (lambda: httpx.InvalidURL(SALT), "fatal", None, None),
    "unexpected-exception": (lambda: RuntimeError(SALT), "fatal", None, None),
}


@pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
def test_classification_and_retries(
    make_reader: MakeReader, notion: FakeNotion, case: Case
) -> None:
    make_reply, kind, status, code = case
    notion.add("GET", f"/v1/pages/{PAGE_ID}", *(make_reply() for _ in range(3)))
    with pytest.raises(ReadError) as caught:
        make_reader(max_attempts=3).get_page(PAGE_ID)
    err = caught.value
    assert (err.kind, err.status, err.code) == (kind, status, code)
    retried = kind in ("limited", "transient")
    assert len(notion.requests) == (3 if retried else 1)
    assert_redacted(err)


def test_codes_that_are_not_plain_identifiers_are_dropped(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    notion.add("GET", f"/v1/pages/{PAGE_ID}", error(418, SALT))
    with pytest.raises(ReadError) as caught:
        make_reader().get_page(PAGE_ID)
    assert (caught.value.kind, caught.value.status, caught.value.code) == (
        "fatal",
        418,
        None,
    )
    assert_redacted(caught.value)


DOCUMENTED_CODES = [
    "invalid_json",
    "invalid_request_url",
    "invalid_request",
    "invalid_grant",
    "validation_error",
    "missing_version",
    "unauthorized",
    "restricted_resource",
    "object_not_found",
    "conflict_error",
    "rate_limited",
    "internal_server_error",
    "bad_gateway",
    "service_unavailable",
    "database_connection_unavailable",
    "gateway_timeout",
    "public_api_request_blocked",
]


@pytest.mark.parametrize("code", DOCUMENTED_CODES)
def test_documented_codes_are_kept(
    make_reader: MakeReader, notion: FakeNotion, code: str
) -> None:
    notion.add("GET", f"/v1/pages/{PAGE_ID}", error(418, code))
    with pytest.raises(ReadError) as caught:
        make_reader().get_page(PAGE_ID)
    assert caught.value.code == code
    assert code in str(caught.value)


@pytest.mark.parametrize(
    ("code", "status", "kind"),
    [
        (TOKEN, 400, "fatal"),
        ("provider_specific_detail", 404, "missing"),
        ("object_not_found_but_longer", 409, "transient"),
        ("Rate_limited", 429, "limited"),
    ],
    ids=["token", "identifier", "documented-prefix", "case-variant"],
)
def test_unknown_codes_are_dropped_and_status_still_classifies(
    make_reader: MakeReader,
    notion: FakeNotion,
    caplog: pytest.LogCaptureFixture,
    code: str,
    status: int,
    kind: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    notion.add("GET", f"/v1/pages/{PAGE_ID}", error(status, code))
    with pytest.raises(ReadError) as caught:
        make_reader().get_page(PAGE_ID)
    err = caught.value
    assert (err.kind, err.status, err.code) == (kind, status, None)
    for text in (
        str(err),
        repr(err),
        "".join(traceback.format_exception(err)),
        caplog.text,
    ):
        assert code not in text
        assert TOKEN not in text
    assert_redacted(err)


@pytest.mark.parametrize(
    ("status", "code", "kind"),
    [
        (429, "rate_limited", "limited"),
        (400, "validation_error", "invalid"),
        (403, "public_api_request_blocked", "blocked"),
    ],
)
def test_a_code_equal_to_the_token_is_never_copied(
    make_reader: MakeReader, notion: FakeNotion, status: int, code: str, kind: str
) -> None:
    # A token that happens to equal a documented code still classifies the
    # error, but is not copied into the error's fields or message.
    notion.add("GET", f"/v1/pages/{PAGE_ID}", error(status, code))
    with pytest.raises(ReadError) as caught:
        make_reader(token=code).get_page(PAGE_ID)
    err = caught.value
    assert (err.kind, err.status, err.code) == (kind, status, None)
    assert code not in str(err)
    assert code not in repr(err)


def test_unexpected_errors_name_their_type_only(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    notion.add("GET", f"/v1/pages/{PAGE_ID}", RuntimeError(SALT))
    with pytest.raises(ReadError, match="RuntimeError"):
        make_reader().get_page(PAGE_ID)


def assert_redacted(err: ReadError) -> None:
    for text in (str(err), repr(err), "".join(traceback.format_exception(err))):
        assert TOKEN not in text
        assert PROVIDER_TEXT not in text
    # Neither the SDK error nor the httpx error may be reachable: both carry
    # Notion's message text, and the httpx response carries the request.
    assert err.__cause__ is None
    assert err.__context__ is None
    assert err.__suppress_context__ is False


def test_a_failure_while_classifying_becomes_a_clean_fatal_error(
    make_reader: MakeReader, notion: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Whatever goes wrong while classifying, the SDK error (which carries
    # Notion's message text) must not leak through as context.
    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"classifier broke {TOKEN} {PROVIDER_TEXT}")

    monkeypatch.setattr(_failures, "_from_response", broken)
    notion.add("GET", f"/v1/pages/{PAGE_ID}", error(503, "service_unavailable"))
    with pytest.raises(ReadError) as caught:
        make_reader(max_attempts=3).get_page(PAGE_ID)
    err = caught.value
    assert err.kind == "fatal"
    assert "RuntimeError" in str(err)
    assert len(notion.requests) == 1
    assert_redacted(err)


def test_error_str_and_repr(make_reader: MakeReader, notion: FakeNotion) -> None:
    notion.add(
        "GET",
        f"/v1/pages/{PAGE_ID}",
        error(429, "rate_limited", headers={"Retry-After": "2"}),
    )
    with pytest.raises(ReadError) as caught:
        make_reader().get_page(PAGE_ID)
    err = caught.value
    assert "429" in str(err)
    assert "rate_limited" in str(err)
    for field in ("limited", "429", "rate_limited", "2.0"):
        assert field in repr(err)


def test_errors_raised_while_handling_another_keep_only_that_context(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    notion.add("GET", f"/v1/pages/{PAGE_ID}", error(404, "object_not_found"))
    reader = make_reader()
    original = ValueError("caller's own error")
    with pytest.raises(ReadError) as caught:
        try:
            raise original
        except ValueError:
            reader.get_page(PAGE_ID)
    assert caught.value.__context__ is original


def test_str_is_the_message_alone() -> None:
    err = ReadError("invalid", "page_id must be a Notion ID.", status=None)
    assert str(err) == "page_id must be a Notion ID."
    assert "invalid" in repr(err)


COPY_ERROR: list[Callable[[Any], Any]] = [
    # Unpickles only what this test just pickled.
    lambda err: pickle.loads(pickle.dumps(err)),  # noqa: S301
    copy.copy,
]


@pytest.mark.parametrize("copy_error", COPY_ERROR, ids=["pickle", "copy"])
def test_errors_survive_pickle_and_copy(
    make_reader: MakeReader, notion: FakeNotion, copy_error: Callable[[Any], Any]
) -> None:
    # Process pools and task queues pickle exceptions to send them back.
    notion.add(
        "GET",
        f"/v1/pages/{PAGE_ID}",
        error(429, "rate_limited", headers={"Retry-After": "2"}),
    )
    with pytest.raises(ReadError) as caught:
        make_reader().get_page(PAGE_ID)
    err = caught.value
    copied = copy_error(err)
    assert type(copied) is ReadError
    assert str(copied) == str(err)
    assert (copied.kind, copied.status, copied.code, copied.retry_after) == (
        "limited",
        429,
        "rate_limited",
        2.0,
    )
    serialized = pickle.dumps(err)
    assert TOKEN.encode() not in serialized
    assert PROVIDER_TEXT.encode() not in serialized


def test_reader_repr_shows_only_its_state(make_reader: MakeReader) -> None:
    reader = make_reader(notion_version="2022-06-28")
    assert "open" in repr(reader)
    reader.close()
    assert "closed" in repr(reader)
    for text in (TOKEN, "2022-06-28"):
        assert text not in repr(reader)


def test_logs_carry_no_token_or_provider_text(
    make_reader: MakeReader,
    notion: FakeNotion,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    notion.add(
        "GET",
        f"/v1/pages/{PAGE_ID}",
        error(429, "rate_limited"),
        error(503, "service_unavailable"),
        httpx.ConnectError(SALT),
        ok({"object": "page", "id": PAGE_ID}),
    )
    make_reader(max_attempts=4).get_page(PAGE_ID)
    events = [r for r in caplog.records if r.name == "notion_core"]
    assert [r.levelno for r in events] == [logging.INFO] * 3
    # Each retry record names the kind and holds the status, the attempt
    # number and the wait as values; the wording around them may change.
    expected = zip(
        events,
        ["limited", "transient", "transient"],
        [429, 503, None],
        [1, 2, 3],
        clock.sleeps,
        strict=True,
    )
    for event, kind, status, attempt, wait in expected:
        message = event.getMessage()
        numbers = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", message)]
        assert kind in message
        assert status is None or status in numbers
        assert attempt in numbers
        assert any(n == pytest.approx(wait, abs=0.005) for n in numbers)
    assert all(r.exc_info is None for r in events)
    assert TOKEN not in caplog.text
    assert PROVIDER_TEXT not in caplog.text
