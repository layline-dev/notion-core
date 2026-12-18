"""Arguments are checked before anything is built or sent."""

import json
import logging
import sys
import traceback
from collections.abc import Iterator, Mapping
from types import MappingProxyType
from typing import Any

import httpx
import pytest

from notion_core import Reader, ReadError, open_reader
from tests.conftest import MakeReader
from tests.fake_notion import (
    BLOCK_ID,
    DATA_SOURCE_ID,
    PAGE_ID,
    TOKEN,
    FakeNotion,
    listing,
    ok,
)


def test_open_reader_returns_a_reader_with_the_defaults() -> None:
    with open_reader(token=TOKEN) as reader:
        assert isinstance(reader, Reader)
        settings = reader._settings
        assert settings.notion_version == "2025-09-03"
        assert settings.timeout_seconds == 30
        assert settings.max_attempts == 1
        assert settings.min_interval_seconds == 0
        assert settings.trust_env is False
        assert reader._http.trust_env is False


def test_open_reader_takes_keywords_only() -> None:
    with pytest.raises(TypeError):
        open_reader(TOKEN)  # type: ignore[call-arg]


BAD_OPTIONS: list[dict[str, Any]] = [
    {"token": ""},
    {"token": " " + TOKEN},
    {"token": TOKEN + "\n"},
    {"token": "tok en"},
    {"token": "t\u00f6ken"},
    {"token": 123},
    {"token": None},
    {"notion_version": "2025-9-3"},
    {"notion_version": "latest"},
    {"notion_version": None},
    {"notion_version": "2025-09-03\n"},
    # Unicode decimal digits: \d would accept them, an HTTP header cannot.
    {"notion_version": "\uff12\uff10\uff12\uff15-\uff10\uff19-\uff10\uff13"},
    {"notion_version": "\u0662\u0660\u0662\u0665-\u0660\u0669-\u0660\u0663"},
    {"notion_version": TOKEN},
    {"timeout_seconds": 0},
    {"timeout_seconds": -1},
    {"timeout_seconds": float("inf")},
    {"timeout_seconds": float("nan")},
    {"timeout_seconds": True},
    {"timeout_seconds": "30"},
    {"timeout_seconds": 10**400},
    {"timeout_seconds": 1e308},
    {"timeout_seconds": 86_400.5},
    {"max_attempts": 0},
    {"max_attempts": 1.5},
    {"max_attempts": True},
    {"max_attempts": "3"},
    {"min_interval_seconds": -0.1},
    {"min_interval_seconds": float("inf")},
    {"min_interval_seconds": float("nan")},
    {"min_interval_seconds": False},
    {"min_interval_seconds": None},
    {"min_interval_seconds": 10**400},
    {"min_interval_seconds": 1e308},
    {"min_interval_seconds": 86_401},
    {"trust_env": 1},
    {"trust_env": "yes"},
    {"trust_env": None},
]


@pytest.mark.parametrize("options", BAD_OPTIONS)
def test_bad_options_are_invalid_and_build_nothing(
    options: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[object] = []

    class Recording(httpx.Client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            built.append(self)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", Recording)
    arguments = {"token": TOKEN, **options}
    with pytest.raises(ReadError) as caught:
        open_reader(**arguments)
    assert caught.value.kind == "invalid"
    assert caught.value.status is None
    assert TOKEN not in str(caught.value)
    for value in options.values():
        if isinstance(value, str) and value:
            assert value not in str(caught.value)
    assert caught.value.__context__ is None
    assert built == []


def test_accepted_options_are_kept() -> None:
    with open_reader(
        token=TOKEN,
        notion_version="2022-06-28",
        timeout_seconds=2.5,
        max_attempts=4,
        min_interval_seconds=0.35,
        trust_env=True,
    ) as reader:
        settings = reader._settings
        assert settings.notion_version == "2022-06-28"
        assert settings.timeout_seconds == 2.5
        assert settings.max_attempts == 4
        assert settings.min_interval_seconds == 0.35
        assert settings.trust_env is True
        assert reader._http.trust_env is True


@pytest.mark.parametrize(
    ("seconds", "milliseconds"),
    [(30, 30_000), (2.5, 2_500), (0.0004, 1), (0.0006, 1), (86_400, 86_400_000)],
)
def test_the_sdk_timeout_is_whole_milliseconds_at_least_one(
    seconds: float, milliseconds: int
) -> None:
    with open_reader(token=TOKEN, timeout_seconds=seconds) as reader:
        assert reader._sdk.options.timeout_ms == milliseconds


def test_largest_accepted_values() -> None:
    with open_reader(
        token=TOKEN,
        timeout_seconds=86_400,
        min_interval_seconds=86_400,
        max_attempts=10**400,
    ) as reader:
        assert reader._settings.min_interval_seconds == 86_400


GOOD_OBJECT_IDS = [
    "00000000-0000-4000-8000-0000000000a1",
    "000000000000400080000000000000a1",
    "ABCDEF00-0000-4000-8000-0000000000A1",
]

BAD_OBJECT_IDS: list[Any] = [
    "",
    "not-an-id",
    "00000000-0000-4000-8000-0000000000a",
    "00000000-0000-4000-8000-0000000000a1x",
    "00000000000040008000-0000000000a1",
    "{00000000-0000-4000-8000-0000000000a1}",
    "urn:uuid:00000000-0000-4000-8000-0000000000a1",
    "00000000-0000-4000-8000-0000000000a1\n",
    "../00000000-0000-4000-8000-0000000000a1",
    "00000000-0000-4000-8000-0000000000a1/children",
    "00000000-0000-4000-8000-0000000000a1?x=1",
    "000000000000400080000000000000g1",
    "\uff10" * 32,
    None,
    123,
    b"000000000000400080000000000000a1",
]


@pytest.mark.parametrize("object_id", GOOD_OBJECT_IDS)
def test_object_ids_with_or_without_dashes_are_sent_as_given(
    make_reader: MakeReader, notion: FakeNotion, object_id: str
) -> None:
    notion.add("GET", f"/v1/pages/{object_id}", ok({"object": "page", "id": object_id}))
    make_reader().get_page(object_id)
    assert notion.requests[0].url.raw_path == f"/v1/pages/{object_id}".encode()


CALLS = {
    "database": lambda r, i: r.get_database(i),
    "data_source": lambda r, i: r.get_data_source(i),
    "query": lambda r, i: r.query_pages(i),
    "children": lambda r, i: r.iter_block_children(i),
    "property_page": lambda r, i: r.iter_property_items(i, "title"),
}


@pytest.mark.parametrize("object_id", BAD_OBJECT_IDS)
def test_bad_object_ids_are_invalid_before_any_request(
    make_reader: MakeReader, notion: FakeNotion, object_id: Any
) -> None:
    with pytest.raises(ReadError) as caught:
        make_reader().get_page(object_id)
    assert caught.value.kind == "invalid"
    assert notion.requests == []


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS.keys())
def test_every_method_checks_its_object_id(
    make_reader: MakeReader, notion: FakeNotion, call: Any
) -> None:
    with pytest.raises(ReadError) as caught:
        call(make_reader(), "../" + PAGE_ID)
    assert caught.value.kind == "invalid"
    assert notion.requests == []


def test_the_token_is_refused_as_an_object_id(
    make_reader: MakeReader,
    notion: FakeNotion,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A token that happens to look like an ID, passed where an ID goes,
    # would otherwise end up in the request line that httpx logs.
    caplog.set_level(logging.DEBUG)
    # Made up, and built from parts so secret scanners do not flag it.
    secret = "0123456789abcdef" * 2
    with pytest.raises(ReadError) as caught:
        make_reader(token=secret).get_page(secret)
    assert caught.value.kind == "invalid"
    assert secret not in str(caught.value)
    assert notion.requests == []
    assert secret not in caplog.text


@pytest.mark.parametrize(
    "property_id",
    [
        TOKEN,
        "x" + TOKEN,
        TOKEN.replace("_", "%5F"),
        TOKEN.replace("_", "%5f"),
    ],
    ids=["equal", "containing", "escaped", "escaped-lowercase"],
)
def test_the_token_is_refused_as_a_property_id(
    make_reader: MakeReader,
    notion: FakeNotion,
    caplog: pytest.LogCaptureFixture,
    property_id: str,
) -> None:
    caplog.set_level(logging.INFO, logger="httpx")
    with pytest.raises(ReadError) as caught:
        make_reader().iter_property_items(PAGE_ID, property_id)
    assert caught.value.kind == "invalid"
    assert TOKEN not in str(caught.value)
    assert property_id not in str(caught.value)
    assert notion.requests == []
    assert TOKEN not in caplog.text
    assert property_id not in caplog.text


BAD_PROPERTY_IDS: list[Any] = [
    "",
    "x/y",
    "x?y",
    "x#y",
    "a\\b",
    ".",
    "..",
    "%2E",
    "%2e",
    "%2e%2e",
    "%2e%2E",
    "%2E%2e",
    ".%2E",
    ".%2e",
    "%2e.",
    "a..b",
    "a%2e%2Eb",
    "a b",
    "a\n",
    "%zz",
    "%4",
    "%",
    "\u00fc",
    "a[b",
    None,
    7,
    b"title",
]


@pytest.mark.parametrize("property_id", BAD_PROPERTY_IDS)
def test_bad_property_ids_are_invalid_before_any_request(
    make_reader: MakeReader, notion: FakeNotion, property_id: Any
) -> None:
    with pytest.raises(ReadError) as caught:
        make_reader().iter_property_items(PAGE_ID, property_id)
    assert caught.value.kind == "invalid"
    assert notion.requests == []


@pytest.mark.parametrize("page_size", [0, 101, -1, 1.0, True, "10", None])
def test_page_size_must_be_1_to_100(make_reader: MakeReader, page_size: Any) -> None:
    with pytest.raises(ReadError) as caught:
        make_reader().iter_block_children(BLOCK_ID, page_size=page_size)
    assert caught.value.kind == "invalid"


def nested(depth: int) -> dict[str, Any]:
    value: dict[str, Any] = {"property": "Name", "title": {"is_not_empty": True}}
    for _ in range(depth):
        value = {"and": [value]}
    return value


def test_a_filter_nested_too_deeply_is_invalid(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    # Built here, not at collection. Python 3.11 json stops at the recursion
    # limit, while 3.12 and later stop at a C-level stack bound that can be
    # far deeper (3.14 encodes 20 000 levels), hence a large multiple.
    too_deep = nested(100 * sys.getrecursionlimit())
    with pytest.raises(ReadError) as caught:
        make_reader().query_pages(DATA_SOURCE_ID, filter=too_deep)
    assert caught.value.kind == "invalid"
    assert caught.value.__context__ is None
    assert notion.requests == []


CALLER_TEXT = "-".join(["caller", "private", "value"])


class UncopyableMapping(Mapping[str, Any]):
    """A mapping that fails while it is copied, quoting the caller's data."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    def __getitem__(self, key: str) -> Any:
        raise self._error

    def __iter__(self) -> Iterator[str]:
        return iter(["property"])

    def __len__(self) -> int:
        return 1


@pytest.mark.parametrize("error_type", [ValueError, TypeError])
@pytest.mark.parametrize("argument", ["filter", "sorts"])
def test_a_mapping_that_fails_to_copy_is_invalid_without_its_text(
    make_reader: MakeReader,
    notion: FakeNotion,
    argument: str,
    error_type: type[Exception],
) -> None:
    mapping = UncopyableMapping(error_type(CALLER_TEXT))
    value: Any = mapping if argument == "filter" else [mapping]
    reader = make_reader()
    with pytest.raises(ReadError) as caught:
        reader.query_pages(DATA_SOURCE_ID, **{argument: value})
    err = caught.value
    assert err.kind == "invalid"
    assert err.__cause__ is None
    assert err.__context__ is None
    assert CALLER_TEXT not in "".join(traceback.format_exception(err))
    assert notion.requests == []


@pytest.mark.parametrize(
    "options",
    [
        {"filter": "status = done"},
        {"filter": ["not", "a", "mapping"]},
        {"filter": {"property": object()}},
        {"filter": {"number": {"equals": float("nan")}}},
        {"filter": {"number": {"equals": float("inf")}}},
        {"filter": {"property": b"Name"}},
        {"filter": {"property": {"Name"}}},
        {"filter": {(1, 2): "Name"}},
        {"filter": {"property": "\ud800"}},
        {"filter": {"\udfff": "Name"}},
        {"sorts": {"property": "Name"}},
        {"sorts": "Name"},
        {"sorts": ["Name"]},
        {"sorts": [{"property": object()}]},
        {"sorts": [{"property": "\ud83d"}]},
    ],
    ids=[
        "text",
        "list",
        "object",
        "nan",
        "inf",
        "bytes",
        "set",
        "tuple-key",
        "lone-surrogate",
        "surrogate-key",
        "sorts-mapping",
        "sorts-text",
        "sorts-of-text",
        "sorts-object",
        "sorts-surrogate",
    ],
)
def test_bad_filter_or_sorts_are_invalid(
    make_reader: MakeReader, notion: FakeNotion, options: dict[str, Any]
) -> None:
    with pytest.raises(ReadError) as caught:
        make_reader().query_pages(PAGE_ID, **options)
    assert caught.value.kind == "invalid"
    assert caught.value.__context__ is None
    assert notion.requests == []


def test_filter_mappings_and_keys_are_sent_as_json(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    # A top-level mapping of any kind is accepted; keys that are not strings
    # are converted as json.dumps converts them.
    notion.add("POST", f"/v1/data_sources/{DATA_SOURCE_ID}/query", ok(listing([])))
    query = MappingProxyType({"and": [nested(20)], 1: True})
    list(make_reader().query_pages(DATA_SOURCE_ID, filter=query))  # type: ignore[arg-type]
    assert notion.body(0) == {"filter": {"and": [nested(20)], "1": True}}


@pytest.mark.parametrize(
    "options",
    [
        {"filter": {1: "a", "1": "b"}},
        {"filter": {"and": [{"property": "Name", True: 1, "true": 2}]}},
        {"filter": {"or": [{"number": {2.5: "x", "2.5": "y"}}]}},
        {"sorts": [{"property": "Name", 1: "ascending", "1": "descending"}]},
        {"sorts": [{"property": "Name", "options": {None: 1, "null": 2}}]},
    ],
    ids=["filter-top", "filter-nested", "filter-deep", "sorts", "sorts-nested"],
)
def test_keys_that_collide_once_converted_are_invalid(
    make_reader: MakeReader, notion: FakeNotion, options: dict[str, Any]
) -> None:
    # json.dumps would write both keys, sending a body with a duplicate key
    # while the snapshot kept only one value; such a query is refused.
    with pytest.raises(ReadError) as caught:
        make_reader().query_pages(DATA_SOURCE_ID, **options)
    err = caught.value
    assert err.kind == "invalid"
    assert "collide" in str(err)
    assert err.__cause__ is None
    assert err.__context__ is None
    assert notion.requests == []


def test_converted_keys_that_do_not_collide_are_sent(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    notion.add("POST", f"/v1/data_sources/{DATA_SOURCE_ID}/query", ok(listing([])))
    query = {"and": [{1: "a", "2": "b", False: "c", None: "d"}]}
    sorts = [{"property": "Name", 7: "x"}]
    list(make_reader().query_pages(DATA_SOURCE_ID, filter=query, sorts=sorts))  # type: ignore[arg-type]
    assert notion.body(0) == {
        "filter": {"and": [{"1": "a", "2": "b", "false": "c", "null": "d"}]},
        "sorts": [{"property": "Name", "7": "x"}],
    }
    assert notion.requests[0].content.count(b'"1"') == 1


@pytest.mark.parametrize(
    "options",
    [
        {"filter": {"property": "Score", "number": {"equals": 10**5000}}},
        {"sorts": [{"property": "Score", "rank": -(10**5000)}]},
    ],
    ids=["filter", "sorts"],
)
def test_integers_json_cannot_encode_are_invalid_when_the_query_is_made(
    make_reader: MakeReader, notion: FakeNotion, options: dict[str, Any]
) -> None:
    # 10**5000 has 5001 digits; set a known conversion limit below that, so
    # the test does not depend on PYTHONINTMAXSTRDIGITS or -X int_max_str_digits.
    reader = make_reader()
    previous = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(4300)
    try:
        with pytest.raises(ReadError) as caught:
            reader.query_pages(DATA_SOURCE_ID, **options)
    finally:
        sys.set_int_max_str_digits(previous)
    err = caught.value
    assert err.kind == "invalid"
    assert err.__cause__ is None
    assert err.__context__ is None
    assert notion.requests == []


def test_the_integer_check_follows_the_interpreter_limit(
    make_reader: MakeReader, notion: FakeNotion
) -> None:
    # The check is the encoder's own; with the digit limit lifted, the same
    # integer is accepted and sent.
    notion.add("POST", f"/v1/data_sources/{DATA_SOURCE_ID}/query", ok(listing([])))
    big = 10**5000
    previous = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(0)
    try:
        number_filter = {"property": "Score", "number": {"equals": big}}
        list(make_reader().query_pages(DATA_SOURCE_ID, filter=number_filter))
        assert json.loads(notion.requests[0].content)["filter"]["number"] == {
            "equals": big
        }
    finally:
        sys.set_int_max_str_digits(previous)
