import pytest

from notion_core import ReadError, Schema
from tests.fake_notion import DATA_SOURCE_ID, PROVIDER_TEXT, ok
from tests.test_wire import assert_notion_request


def source(**properties):
    return {"object": "data_source", "id": DATA_SOURCE_ID, "properties": properties}


def prop(kind, key="p", **config):
    return {"id": key, "type": kind, kind: config}


# Vary synthetic properties independently of any revision-specific API behavior.
@pytest.mark.parametrize(
    "version,field",
    [
        ("2025-09-03", prop("number", format="percent")),
        ("2026-12-01", prop("select", options=[{"name": "Open", "id": "o"}])),
    ],
)
def test_schema_wire(make_reader, notion, version, field):
    path = f"/v1/data_sources/{DATA_SOURCE_ID}"
    body = source(Name=prop("title", "title"), Extra=field)
    body["id"] = DATA_SOURCE_ID.replace("-", "").upper()
    notion.add("GET", path, ok(body))
    schema = make_reader(notion_version=version).get_schema(source_id=DATA_SOURCE_ID)
    assert schema.raw == body
    (request,) = notion.requests
    assert_notion_request(request, "GET", path, version=version)


@pytest.mark.parametrize(
    "changes",
    [
        {"object": "database"},
        {"id": None},
        {"id": "1" * 32},
        {"id": "{" + DATA_SOURCE_ID + "}"},
        {"properties": None},
        {"properties": {"X": []}},
        *[
            source(X=x)
            for x in [
                {},
                {"type": "title", "title": {}},
                prop("title", " "),
                {"id": "a", "type": []},
                {"type": "title", "id": "a"},
                prop("title") | {"title": None},
                prop("title") | {"name": "other"},
                prop("status", options={}),
                prop("select", options=[{}]),
                prop("status", options=[], groups=[None]),
            ]
        ],
        source(X=prop("title"), Y=prop("number")),
    ],
)
def test_redacted(make_reader, notion, changes):
    body = source() | changes | {"description": PROVIDER_TEXT}
    notion.add("GET", f"/v1/data_sources/{DATA_SOURCE_ID}", ok(body))
    with pytest.raises(ReadError) as exc:
        make_reader().get_schema(DATA_SOURCE_ID)
    assert exc.value.kind == "malformed"
    assert PROVIDER_TEXT not in str(exc.value)
    assert exc.value.__context__ is None


def test_relation_direction_and_reciprocal_identity():
    target = "4" * 32
    forward = prop(
        "relation",
        "P%2F",
        data_source_id=target,
        type="single_property",
        single_property={},
    )
    before = Schema(source(Link=forward))
    assert before.by_id("P%2F").config["single_property"] == {}
    dual = prop(
        "relation",
        "P%2F",
        data_source_id=target,
        type="dual_property",
        dual_property={"synced_property_id": "R%3A"},
    )
    after = Schema(source(Link=dual))
    assert after.by_name("Link").config["dual_property"]["synced_property_id"] == "R%3A"
    assert [c.kind for c in before.diff(after)] == ["config"]
    assert after.by_id("P%2F").config["data_source_id"] == target


def test_diff():
    old = Schema(
        source(
            Before=prop("title", "a"),
            Amount=prop("number", "b", format="euro"),
            Tags=prop("select", "c", options=[{"id": "o", "name": "Blue"}]),
            Replace=prop("title", "x"),
        )
    )
    body = source(
        After=prop("rich_text", "a"),
        Amount=prop("number", "b", format="dollar"),
        Tags=prop("select", "c", options=[{"id": "o", "name": "Red"}]),
        Replace=prop("title", "y"),
    )
    body["id"] = DATA_SOURCE_ID.replace("-", "").upper()
    assert old.diff(old) == ()
    newer = Schema(body)
    changes = old.diff(newer)
    assert [
        (c.kind, c.before and c.before.name, c.after and c.after.name) for c in changes
    ] == [
        ("renamed", "Before", "After"),
        ("type", "Before", "After"),
        ("config", "Amount", "Amount"),
        ("options", "Tags", "Tags"),
        ("removed", "Replace", None),
        ("added", None, "Replace"),
    ]
    option_change = changes[3]
    assert option_change.before and option_change.after
    option_change.before.options[0]["name"] = "Edited"
    option_change.after.options[0].clear()
    assert old.by_id("c").options[0]["name"] == "Blue"
    assert newer.by_id("c").options[0]["name"] == "Red"


def choices(value, *, reverse=False, reorder_keys=False):
    nested = {"items": [{"flag": value}], "other": None}
    if reorder_keys:
        nested = dict(reversed(nested.items()))
    options = [{"id": "a", "name": "A", "extra": nested}, {"id": "b", "name": "B"}]
    if reverse:
        options.reverse()
    return Schema(source(Tag=prop("select", options=options, extra=nested)))


@pytest.mark.parametrize("flag,number", [(True, 1), (False, 0)])
def test_nested_json_types(flag, number):
    changes = choices(flag).diff(choices(number))
    assert [c.kind for c in changes] == ["options", "config"]


def test_json_order():
    old = choices(True)
    assert old.diff(choices(True, reorder_keys=True)) == ()
    assert [c.kind for c in old.diff(choices(True, reverse=True))] == ["options"]


def test_no_cross_source_pairing():
    old = Schema(source(A=prop("title", "title")))
    new = Schema(source(B=prop("title", "title")) | {"id": "a" * 32})
    assert [c.kind for c in old.diff(new)] == ["removed", "added"]


@pytest.mark.parametrize(
    "definition",
    [
        prop("title", "bad id"),
        prop("title", "%zz"),
        prop("title", ".."),
        prop("select", options=[{"id": "1", "name": "A"}, {"id": "2", "name": "A"}]),
        prop(
            "status",
            options=[],
            groups=[{"id": "g", "name": "Group", "option_ids": "abc"}],
        ),
        prop("relation", data_source_id="bad"),
    ],
)
def test_uncertain_metadata(definition):
    with pytest.raises(ValueError):
        Schema(source(A=definition))


def test_future_config_and_exact_ids():
    old = Schema(source(A=prop("future", "%3A", options=None)))
    new = Schema(source(B=prop("future", "%3A", options={"custom": 1})))
    assert [c.kind for c in old.diff(new)] == ["renamed", "config"]
    other = Schema(source(B=prop("future", ":", options=None)))
    assert [c.kind for c in old.diff(other)] == ["removed", "added"]


@pytest.mark.parametrize("duplicate", ["id", "name"])
@pytest.mark.parametrize("field", ["options", "groups"])
def test_ambiguous_status_entries(field, duplicate):
    first = {"id": "a", "name": "Open"}
    second = {"id": "b", "name": "Closed"}
    second[duplicate] = first[duplicate]
    config = {"options": [], "groups": []}
    config[field] = [first, second]
    with pytest.raises(ValueError, match="Ambiguous option or group"):
        Schema(source(State=prop("status", **config)))


def test_snapshot():
    options = [{"id": "o", "name": "Open", "color": "green"}]
    groups = [{"name": "Doing", "id": "g", "option_ids": ["o"]}]
    body = source(
        State=prop("status", "%3A", options=options, groups=groups),
        Link=prop("relation", "r", data_source_id=DATA_SOURCE_ID),
        Other=prop("future", "f", extra=True),
    )
    schema = Schema(body)
    options.clear()
    schema.raw["properties"].clear()
    schema.properties["State"].groups[0]["option_ids"].clear()
    state = schema.by_id("%3A")
    assert schema.by_name("State") == state
    assert state.groups == groups
    assert schema.by_type("status") == (state,)
    assert schema.by_name("Link").config["data_source_id"] == DATA_SOURCE_ID
    assert schema.by_id("f").raw["future"] == {"extra": True}
    state.options[0].clear()
    assert schema.by_id("%3A").options[0]["color"] == "green"
    with pytest.raises(ValueError):
        Schema(source() | {"request_status": {"type": "incomplete"}})
