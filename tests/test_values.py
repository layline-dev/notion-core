from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from notion_core import Schema
from notion_core.values import DateRange, decode, encode, validate
from tests.fake_notion import PAGE_ID, ok
from tests.test_schema import prop, source

DAY = date(2026, 1, 1)
TIME = datetime.fromisoformat("2026-01-01T09:00:00Z")
OPTIONS = [{"name": "Green", "id": "g"}]


def wire(kind, value, **meta):
    return {"type": kind, kind: value, **meta}


@pytest.mark.parametrize(
    "kind,raw,expected",
    [
        ("title", [{"plain_text": "A"}, {"plain_text": "B"}], "AB"),
        ("rich_text", [], ""),
        ("select", None, None),
        ("status", {"name": "Open"}, "Open"),
        ("multi_select", [{"name": "A"}], ["A"]),
        ("people", [{"id": PAGE_ID}], [PAGE_ID]),
        ("relation", [], []),
        ("checkbox", False, False),
        ("number", 0, 0),
        ("phone_number", None, None),
        ("url", "u", "u"),
        ("date", None, None),
        ("date", {"start": "2026-01-01"}, DAY),
        (
            "date",
            {"start": TIME.isoformat(), "end": TIME.isoformat()},
            DateRange(TIME, TIME),
        ),
        ("date", {"start": "2026-01-01T09:00:00", "time_zone": "UTC"}, TIME),
        ("created_time", TIME.isoformat(), TIME),
        ("last_edited_by", {"id": PAGE_ID}, PAGE_ID),
        ("unique_id", {"prefix": "X", "number": 0}, "X-0"),
        ("unique_id", {"number": 3}, 3),
        ("formula", wire("boolean", False), False),
        ("formula", wire("date", {"start": DAY.isoformat()}), DAY),
        ("rollup", wire("number", 0), 0),
        ("rollup", wire("array", [wire("number", 1), wire("select", None)]), [1, None]),
    ],
)
def test_decode_parity(kind, raw, expected):
    assert decode({"X": wire(kind, raw)}) == {"X": expected}


@pytest.mark.parametrize(
    "entry",
    [
        wire("formula", wire("boolean", None)),
        wire("unique_id", {"prefix": "X", "number": None}),
    ],
)
def test_nullable_results(entry):
    result = decode(
        {
            "X": entry,
            "Flag": wire("formula", wire("boolean", False)),
            "ID": wire("unique_id", {"prefix": None, "number": 0}),
        }
    )
    assert result["X"] is None and result["Flag"] is False
    assert type(result["ID"]) is int and result["ID"] == 0


def assert_rejected(entry):
    with pytest.raises(ValueError) as caught:
        decode({"private-name": entry})
    assert str(caught.value) == "Malformed or potentially incomplete page properties."
    assert caught.value.__context__ is caught.value.__cause__ is None


@pytest.mark.parametrize(
    "entry",
    [
        wire("checkbox", None),
        wire("formula", wire("boolean", 0)),
        wire("unique_id", {}),
        wire("unique_id", None),
        wire("unique_id", {"number": True}),
        wire("unique_id", {"number": 0, "prefix": False}),
        wire("unique_id", {"number": None, "prefix": ["private"]}),
        wire("created_by", {"id": "private"}),
        wire("last_edited_by", None),
        wire("created_time", "2026-01-01"),
        wire("last_edited_time", "2026-01-01T12:00:00"),
        wire("created_time", None),
        wire("people", [{"type": "group", "id": PAGE_ID}]),
        wire("date", {"start": "2026-01-01", "time_zone": "UTC"}),
        wire("date", {"start": "2026-01-01T12:00:00", "time_zone": ""}),
    ],
)
def test_invalid_results_and_audit(entry):
    assert_rejected(entry)


@pytest.mark.parametrize("mixed", [False, True])
def test_people_groups_remain_raw(mixed):
    user = {"object": "user", "id": PAGE_ID}
    group = {"object": "group", "id": "1" * 32}
    entry = wire("people", [user, group] if mixed else [group])
    assert_rejected(entry)
    assert entry["people"][-1] == {"object": "group", "id": "1" * 32}
    assert single("people", decode({"X": wire("people", [user])})["X"]) == [user]


@pytest.mark.parametrize(
    "zone",
    [
        "",
        False,
        [],
        "Not/AZone",
        "../UTC",
        "/UTC",
        "UTC\x00",
        pytest.param("x" * 5000, id="long"),
    ],
)
def test_bad_zone_even_with_offset(zone):
    assert_rejected(wire("date", {"start": TIME.isoformat(), "time_zone": zone}))


@pytest.mark.parametrize("endpoint", ["start", "end"])
@pytest.mark.parametrize(
    "bad",
    [
        "2025-03-09T02:30:00",
        "2025-03-09T02:30:00-05:00",
        "2025-11-02T01:30:00",
        "2025-07-01T12:00:00-05:00",
        "2025-06-01",
        "20250601",
    ],
)
def test_bad_zoned_endpoint(endpoint, bad):
    raw = {
        "start": "2025-01-01T12:00:00",
        "end": "2025-12-01T12:00:00",
        "time_zone": "America/New_York",
    }
    raw[endpoint] = bad
    assert_rejected(wire("date", raw))


@pytest.mark.parametrize("zone", [None, "Asia/Kathmandu"])
def test_non_hour_offset(zone):
    start = "2026-01-01T09:00:00+05:45"
    raw = {"start": start, "time_zone": zone}
    assert decode({"X": wire("date", raw)})["X"].isoformat() == start


def test_named_zone_fold_order():
    first = "2025-11-02T01:45:00-04:00"
    last = "2025-11-02T01:15:00-05:00"
    raw = {"start": first, "end": last, "time_zone": "America/New_York"}
    span = decode({"X": wire("date", raw)})["X"]
    assert (span.start.fold, span.end.fold) == (0, 1)
    assert single("date", span) == {"start": first, "end": last}
    assert_rejected(wire("date", raw | {"start": last, "end": first}))


def test_decimal_underflow():
    with pytest.raises(ValueError):
        single("number", Decimal("-1e-500"))
    assert single("number", Decimal("0e-500")) == 0


def test_raw_fallback():
    props = {"X": wire("future", {"nested": []}, id="p")}
    result = decode(props)
    result["X"]["nested"].append(1)
    assert props == {"X": wire("future", {"nested": []}, id="p")}


@pytest.mark.parametrize(
    "entry",
    [
        None,
        {},
        {"type": "number"},
        wire("checkbox", 0),
        wire("date", {"start": "bad"}),
        wire("relation", [], has_more=True),
        wire("relation", [], has_more=0),
        wire("title", [{}]),
        wire("people", [{"id": PAGE_ID}] * 25),
        wire("rich_text", [{"plain_text": "x"}] * 25),
        wire("rollup", {"type": "incomplete"}),
        wire("rollup", wire("array", [wire("relation", [], has_more=True)])),
        wire("number", 1, next_cursor="next"),
        wire("number", 1, request_status={"type": "incomplete"}),
        wire("select", {}),
        wire("people", {}),
        wire("title", "not a list"),
    ],
)
def test_incomplete_or_malformed(entry):
    with pytest.raises(ValueError):
        decode({"X": entry})


@pytest.mark.parametrize("next_url", ["https://next.invalid/opaque", "", 0, False])
@pytest.mark.parametrize(
    "entry",
    [wire("files", []), wire("relation", [{"id": PAGE_ID}], has_more=False)],
)
def test_decode_rejects_non_null_next_url(entry, next_url):
    with pytest.raises(ValueError, match="incomplete"):
        decode({"X": entry | {"next_url": next_url}})


@pytest.mark.parametrize(
    "result",
    [
        wire("array", [], next_url="next"),
        wire("array", [wire("files", [], next_url=False)]),
    ],
)
def test_decode_rejects_nested_next_url(result):
    with pytest.raises(ValueError, match="incomplete"):
        decode({"X": wire("rollup", result)})


@pytest.mark.parametrize("meta", [{}, {"next_url": None}])
def test_decode_complete_files_and_relations(meta):
    files = [
        {"name": "a", "type": "external", "external": {"url": "https://a.invalid"}}
    ]
    assert decode(
        {
            "F": wire("files", files, **meta),
            "R": wire("relation", [{"id": PAGE_ID}], **meta),
            "Empty F": wire("files", [], **meta),
            "Empty R": wire("relation", [], **meta),
        }
    ) == {"F": files, "R": [PAGE_ID], "Empty F": [], "Empty R": []}


def test_get_page_preserves_next_url_but_decode_rejects_it(notion, make_reader):
    props = {"F": wire("files", [], next_url="https://next.invalid/opaque")}
    page = {"object": "page", "id": PAGE_ID, "properties": props}
    notion.add("GET", f"/v1/pages/{PAGE_ID}", ok(page))
    raw = make_reader().get_page(PAGE_ID)
    assert raw == page
    with pytest.raises(ValueError, match="incomplete"):
        decode(raw["properties"])
    assert len(notion.requests) == 1


def single(kind, value):
    schema = Schema(source(X=prop(kind, options=OPTIONS)))
    assert validate(schema, {"X": value}) is None
    return encode(schema, {"X": value})["X"][kind]


@pytest.mark.parametrize(
    "kind,value,expected",
    [
        ("number", 0, 0),
        ("number", Decimal("2.25"), 2.25),
        ("number", Decimal("2"), 2),
        ("number", None, None),
        ("checkbox", False, False),
        ("people", [PAGE_ID], [{"object": "user", "id": PAGE_ID}]),
        ("relation", (PAGE_ID,), [{"id": PAGE_ID}]),
        ("relation", None, []),
        ("date", DAY, {"start": DAY.isoformat(), "end": None}),
        (
            "date",
            DateRange(TIME, TIME),
            {"start": TIME.isoformat(), "end": TIME.isoformat()},
        ),
        ("date", None, None),
        ("email", "", None),
        ("url", "x" * 2000, "x" * 2000),
        ("phone_number", None, None),
        ("title", "", []),
        ("rich_text", None, []),
        ("select", "Green", {"id": "g"}),
        ("multi_select", {"Green"}, [{"id": "g"}]),
        ("status", "Green", {"id": "g"}),
        ("select", None, None),
        ("multi_select", None, []),
    ],
)
def test_wire_parity(kind, value, expected):
    assert single(kind, value) == expected


@pytest.mark.parametrize(
    "kind,value",
    [
        ("number", True),
        ("number", "1"),
        ("number", float("nan")),
        ("number", float("inf")),
        ("number", Decimal("sNaN")),
        ("number", Decimal("1e99999")),
        ("checkbox", None),
        ("checkbox", 0),
        ("date", DateRange(DAY, TIME)),
        ("date", "today"),
        ("date", DateRange(TIME, datetime(2026, 1, 1))),
        ("date", DateRange(DAY, date.min)),
        ("people", "x"),
        ("relation", ["bad"]),
        ("people", [PAGE_ID] * 101),
        ("title", 5),
        ("title", "a" * 200001),
        ("rich_text", "\ud800"),
        ("email", "a" * 201),
        ("url", 1),
        ("phone_number", "x" * 201),
        ("multi_select", ["Green"] * 101),
        ("select", "New"),
        ("multi_select", ["Green", "New"]),
        ("status", "g"),
        ("formula", False),
        ("rollup", None),
        ("future", 1),
        ("files", []),
        ("created_time", TIME),
    ],
)
def test_invalid(kind, value):
    with pytest.raises(ValueError):
        single(kind, value)


@pytest.mark.parametrize("reverse", [True, False])
def test_repeated_hour(reverse):
    zone = ZoneInfo("America/New_York")
    first = datetime(2025, 11, 2, 1, 45, tzinfo=zone, fold=0)
    second = datetime(2025, 11, 2, 1, 15, tzinfo=zone, fold=1)
    if reverse:
        with pytest.raises(ValueError, match="ends before"):
            single("date", DateRange(second, first))
    else:
        assert single("date", DateRange(first, second)) == {
            "start": "2025-11-02T01:45:00-04:00",
            "end": "2025-11-02T01:15:00-05:00",
        }


def test_naive_range():
    start = datetime(2025, 11, 2, 1, 15)
    end = start.replace(minute=45)
    assert single("date", DateRange(start, end)) == {
        "start": start.isoformat(),
        "end": end.isoformat(),
    }


@pytest.mark.parametrize("kind", ["select", "status", "multi_select"])
def test_repeated_choice_lookup_without_copy_or_scan(kind):
    visits = []

    class Options(list):
        def __iter__(self):
            visits.append("iteration")
            return super().__iter__()

    options = Options({"name": str(i), "id": f"id-{i}"} for i in range(32))
    schema = Schema(source(X=prop(kind, options=options)))
    visits.clear()  # Snapshot construction copies and validates the options.
    values = {"X": ["31", "31"] if kind == "multi_select" else "31"}
    expected = {"id": "id-31"}
    for _ in range(2):
        validate(schema, values)
        assert encode(schema, values)["X"][kind] == (
            [expected, expected] if kind == "multi_select" else expected
        )
    assert not visits


def test_exact_choices_across_fields_and_refresh():
    options = [{"name": "É", "id": "%3A"}, {"name": "é", "id": ":"}]
    body = source(
        Tags=prop("multi_select", options=options),
        State=prop(
            "status",
            "s",
            options=[{"name": "É", "id": "state"}],
            groups=[{"name": "É", "id": "group", "option_ids": ["state"]}],
        ),
    )
    old = Schema(body)
    old.by_name("Tags").options[0].clear()
    options[0]["name"] = "Renamed"
    options[1]["id"] = "new"
    new = Schema(body)
    assert encode(old, {"Tags": ["é", "É", "é"], "State": "É"}) == {
        "Tags": {"multi_select": [{"id": ":"}, {"id": "%3A"}, {"id": ":"}]},
        "State": {"status": {"id": "state"}},
    }
    assert encode(new, {"Tags": ["Renamed", "é"], "State": None}) == {
        "Tags": {"multi_select": [{"id": "%3A"}, {"id": "new"}]},
        "State": {"status": None},
    }
    for snapshot, name in [(old, "Renamed"), (new, "É"), (old, "E\u0301")]:
        with pytest.raises(ValueError, match="existing option name"):
            validate(snapshot, {"Tags": [name]})


@pytest.mark.parametrize("kind", ["select", "status", "multi_select"])
@pytest.mark.parametrize("bad", ["private", ["private"], {"private": 1}])
def test_choice_error_redacted(kind, bad):
    schema = Schema(source(X=prop(kind, options=OPTIONS)))
    for operation in (validate, encode):
        with pytest.raises(ValueError) as caught:
            operation(schema, {"X": [bad] if kind == "multi_select" else bad})
        assert str(caught.value) == "Expected an existing option name."
        assert caught.value.__context__ is caught.value.__cause__ is None


@pytest.mark.parametrize("kind", ["select", "status", "multi_select"])
@pytest.mark.parametrize("name", ["A", "private"])
def test_unhashable_option_name(kind, name):
    class U(str):
        __hash__ = None

        def __str__(self):
            pytest.fail("Option lookup called overridden __str__")

    schema = Schema(source(X=prop(kind, options=[{"name": "A", "id": "a"}])))
    values = {"X": [U(name)] if kind == "multi_select" else U(name)}
    if name == "A":
        validate(schema, values)
        expected = {"id": "a"}
        assert encode(schema, values)["X"][kind] == (
            [expected] if kind == "multi_select" else expected
        )
    else:
        for operation in (validate, encode):
            with pytest.raises(ValueError) as caught:
                operation(schema, values)
            assert str(caught.value) == "Expected an existing option name."
            assert caught.value.__context__ is caught.value.__cause__ is None


def test_partial_encode(monkeypatch):
    schema = Schema(source(X=prop("checkbox"), Y=prop("title", "t")))

    def no_full_copy(self):
        pytest.fail("Accessed all properties for a partial update")

    monkeypatch.setattr(Schema, "properties", property(no_full_copy))
    assert encode(schema, {"X": False}) == {"X": {"checkbox": False}}


def test_unknown_name_redacted():
    with pytest.raises(ValueError) as caught:
        encode(Schema(source()), {"private-name": "private-value"})
    assert "private" not in repr(caught.value)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None


def test_supplied_only():
    schema = Schema(source(X=prop("checkbox"), Y=prop("title", "t")))
    assert encode(schema, {}) == {}
    assert encode(schema, {"X": False}) == {"X": {"checkbox": False}}
    for bad in [{"Unknown": 1}, [], {"X": 1}]:
        with pytest.raises(ValueError):
            encode(schema, bad)


def test_additional_invalid_inputs():
    for entry in [
        wire("date", []),
        wire("title", [{"plain_text": 1}]),
        wire("relation", [{"id": "bad"}]),
        wire("people", [{"id": ""}]),
        wire("unique_id", {"number": []}),
        wire("number", 1, incomplete_reason="limit"),
    ]:
        with pytest.raises(ValueError):
            decode({"X": entry})
    with pytest.raises(ValueError):
        decode([])
    with pytest.raises(ValueError):
        single("number", 10**500)


def test_preview_boundary():
    ids = [{"id": PAGE_ID}] * 25
    assert decode({"X": wire("relation", ids, has_more=False)}) == {"X": [PAGE_ID] * 25}
    with pytest.raises(ValueError):
        decode({"X": wire("relation", ids)})


@pytest.mark.parametrize("kind", ["email", "phone_number", "url"])
@pytest.mark.parametrize("operation", [validate, encode])
def test_short_text_redaction(kind, operation):
    schema = Schema(source(X=prop(kind)))
    with pytest.raises(ValueError) as caught:
        operation(schema, {"X": "private-marker\ud800"})
    assert "private-marker" not in repr(caught.value)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None


@pytest.mark.parametrize(
    "kind",
    [
        "title",
        "rich_text",
        "number",
        "checkbox",
        "select",
        "multi_select",
        "status",
        "date",
        "url",
        "email",
        "phone_number",
        "people",
        "relation",
    ],
)
def test_native_property(kind):
    field = Schema(source(X=prop(kind, options=OPTIONS))).by_name("X")
    assert field.writable and not field.read_only and not field.unsupported
    single(kind, False if kind == "checkbox" else None)


@pytest.mark.parametrize(
    "kind",
    [
        "formula",
        "rollup",
        "created_time",
        "last_edited_time",
        "created_by",
        "last_edited_by",
        "unique_id",
        "button",
        "verification",
        "files",
        "future",
    ],
)
def test_non_native_property(kind):
    schema = Schema(source(X=prop(kind)))
    field = schema.by_id("p")
    unsupported = kind in ("files", "future")
    assert not field.writable
    assert field.read_only is not unsupported
    assert field.unsupported is unsupported
    with pytest.raises(ValueError, match="Unsupported" if unsupported else "read-only"):
        encode(schema, {"X": None})


def test_units():
    prefix = "x" * 1999
    assert single("title", prefix + "💚") == [
        {"type": "text", "text": {"content": x}} for x in (prefix, "💚")
    ]
    assert len(single("rich_text", "💚" * 100000)) == 100
    assert len(single("relation", [PAGE_ID] * 100)) == 100
