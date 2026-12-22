"""Targeted schema writes through the real SDK and guarded transport."""

import httpx
import pytest

from notion_core import _reader, bulk
from notion_core.schema import Schema
from notion_core.writes import WriteError, open_writer
from tests.fake_notion import (
    DATA_SOURCE_ID,
    DATABASE_ID,
    PAGE_ID,
    PROVIDER_TEXT,
    TOKEN,
    error,
    ok,
)

PATH = f"/v1/data_sources/{DATA_SOURCE_ID}"
TEXT = {"rich_text": {}}
PAIR = {
    "relation": {
        "data_source_id": DATA_SOURCE_ID,
        "type": "dual_property",
        "dual_property": {"synced_property_name": "Other"},
    }
}
NEW = {"name": "New", "color": "green", "group": "To-do"}
MOVE = {"id": "work", "color": "blue", "group": "Complete", "description": "done"}


def status(*items):
    return {"%3AS": {"status": {"options": list(items)}}}


def prop(name, uid, kind, **config):
    return {"name": name, "id": uid, "type": kind, kind: config}


def source():
    return {
        "object": "data_source",
        "id": DATA_SOURCE_ID,
        "in_trash": False,
        "parent": {"type": "database_id", "database_id": DATABASE_ID},
        "properties": {
            "Name": prop("Name", "title", "title"),
            "Notes": prop("Notes", "%3An", "rich_text")
            | {"description": "private title"},
            "State": prop(
                "State",
                "%3AS",
                "status",
                default_option="Doing",
                options=[
                    {
                        "id": "local",
                        "name": "Custom",
                        "color": "red",
                        "description": "keep",
                    },
                    {"id": "work", "name": "Doing", "color": "gray"},
                ],
                groups=[
                    {"name": "To-do", "id": "a", "option_ids": ["local"]},
                    {"name": "In progress", "id": "b", "option_ids": ["work"]},
                    {"name": "Complete", "id": "c", "option_ids": []},
                ],
            ),
        },
    }


def after():
    raw = source()
    props = raw["properties"]
    props["Memo"] = props.pop("Notes") | {"name": "Memo"}
    props["Summary"] = prop("Summary", "new1", "rich_text") | {"description": "short"}
    for name, uid, other, other_id in [
        ("Forward", "fwd", "Other", "rev"),
        ("Other", "rev", "Forward", "fwd"),
    ]:
        props[name] = prop(
            name,
            uid,
            "relation",
            data_source_id=DATA_SOURCE_ID,
            database_id=DATABASE_ID,
            type="dual_property",
            dual_property={
                "synced_property_id": other_id,
                "synced_property_name": other,
            },
        )
    config = props["State"]["status"]
    config["options"][1].update(color="blue", description="done")
    config["options"].append(
        {"id": "new2", "name": "New", "color": "green", "description": None}
    )
    for group, members in zip(
        config["groups"], [["local", "new2"], [], ["work"]], strict=True
    ):
        group["option_ids"] = members
    return raw


@pytest.fixture(autouse=True)
def wire(notion, clock, monkeypatch):
    runtime = clock.runtime(httpx.MockTransport(notion.handler))
    monkeypatch.setattr(_reader, "_runtime", lambda: runtime)


EXPRESSION = ' prop("Units") * 2 '
FORMULA = {"formula": {"expression": EXPRESSION}}


@pytest.mark.parametrize("bad", [None, "receipt", "readback"])
def test_formula(notion, bad):
    def result(step):
        raw = source()
        raw["properties"]["Score"] = prop(
            "Score", "calc", "formula", expression="0" if step == bad else EXPRESSION
        )
        return raw

    notion.add("GET", PATH, ok(source()), ok(result("readback")))
    notion.add("PATCH", PATH, ok(result("receipt")))
    with open_writer(token=TOKEN) as w:
        if bad:
            with pytest.raises(WriteError) as exc:
                add_typed(w, {"Score": FORMULA})
            assert exc.value.outcome == "unknown"
        else:
            assert add_typed(w, {"Score": FORMULA}).raw == result("readback")
    assert notion.body(1) == {"properties": {"Score": FORMULA}}


@pytest.mark.parametrize(
    "definition",
    [
        *[{"formula": {"expression": expr}} for expr in (None, 1, "", " \t")],
        {"formula": {"expression": "1", "id": "extra"}},
        FORMULA | {"description": "extra"},
    ],
)
def test_formula_invalid(notion, definition):
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        add_typed(w, {"Score": definition})
    assert exc.value.outcome == "not_sent" and not notion.requests


NUMBER = {"number": {"format": "number"}}
OPTIONS = [{"name": "Low"}, {"name": "High"}]
SELECT = {"select": {"options": OPTIONS}}
TYPED = {"Quantity": NUMBER, "Priority": SELECT}


OTHER = "00000000-0000-4000-8000-0000000000c2"
OTHER_PATH = f"/v1/data_sources/{OTHER}"
CROSS = {
    "relation": {
        "data_source_id": OTHER,
        "type": "dual_property",
        "dual_property": {"synced_property_name": "Group"},
    }
}


def sources(database=PAGE_ID, *, linked=False):
    left, right = source(), source() | {"id": OTHER}
    right["parent"]["database_id"] = database
    left["properties"]["Units"] = prop("Units", "%3Au", "number", format="number")
    if linked:
        for origin, target, name, uid, reverse, rid in [
            (left, right, "Items", "fwd", "Group", "%3Ar"),
            (right, left, "Group", "%3Ar", "Items", "fwd"),
        ]:
            origin["properties"][name] = prop(
                name,
                uid,
                "relation",
                data_source_id=target["id"],
                database_id=target["parent"]["database_id"],
                type="dual_property",
                dual_property={
                    "synced_property_name": reverse,
                    "synced_property_id": rid,
                },
            )
    return left, right


def cross(w, left, right, additions=None, updates=None):
    return w.update_schema(
        left["id"],
        expected=Schema(left),
        related=Schema(right) if right else None,
        additions={"Items": CROSS} if additions is None else additions,
        updates=updates or {},
    )


@pytest.mark.parametrize("database", [DATABASE_ID, PAGE_ID])
def test_cross_wire(notion, database):
    left, right = sources(database)
    result, reverse = sources(database, linked=True)
    notion.add("GET", PATH, ok(left), ok(result | {"request_id": "fresh"}))
    notion.add("GET", OTHER_PATH, ok(right), ok(reverse))
    notion.add("PATCH", PATH, ok(result))
    with open_writer(token=TOKEN) as w:
        assert cross(w, left, right).raw == result | {"request_id": "fresh"}
    assert [(r.method, r.url.path) for r in notion.requests] == [
        ("GET", PATH),
        ("GET", OTHER_PATH),
        ("PATCH", PATH),
        ("GET", PATH),
        ("GET", OTHER_PATH),
    ]
    assert notion.body(2) == {"properties": {"Items": CROSS}}


@pytest.mark.parametrize(
    "additions,updates",
    [
        ({"Items": CROSS, "More": TEXT}, {}),
        ({"Items": CROSS}, {"%3An": {"description": "new"}}),
        ({"Items": PAIR}, {}),
        ({"Items": TEXT}, {}),
        ({":U": CROSS}, {}),
        ({"Items": {"relation": CROSS["relation"] | {"data_source_id": PAGE_ID}}}, {}),
        (
            {
                "Items": {
                    "relation": CROSS["relation"]
                    | {
                        "dual_property": {
                            "synced_property_name": "Group",
                            "synced_property_id": "given",
                        }
                    }
                }
            },
            {},
        ),
    ],
)
def test_cross_invalid(notion, additions, updates):
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        cross(w, *sources(), additions, updates)
    assert exc.value.outcome == "not_sent" and not notion.requests


@pytest.mark.parametrize("problem", ["missing", "same", "alias", "parent"])
def test_cross_snapshot_invalid(notion, problem):
    left, right = sources()
    if problem == "missing":
        right = None
    elif problem == "same":
        right["id"] = DATA_SOURCE_ID.replace("-", "")
    elif problem == "alias":
        right["properties"]["Notes"]["id"] = "%47roup"
    else:
        right["parent"]["database_id"] = DATA_SOURCE_ID
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        cross(w, left, right)
    assert exc.value.outcome == "not_sent" and not notion.requests


@pytest.mark.parametrize("with_related", [False, True])
def test_cross_no_conversion(notion, with_related):
    left, right = sources()
    left["properties"]["Items"] = prop(
        "Items",
        "fwd",
        "relation",
        type="single_property",
        single_property={},
        limit=1,
        data_source_id=OTHER,
        database_id=PAGE_ID,
    )
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        cross(w, left, right if with_related else None, {}, {"fwd": CROSS})
    assert exc.value.outcome == "not_sent" and not notion.requests


@pytest.mark.parametrize(
    "step", ["before", "receipt", "primary", "related", "lost", "timeout"]
)
def test_cross_failure(notion, step):
    left, right = sources()
    receipt, reverse = sources(linked=True)
    primary, _ = sources(linked=True)
    stale = sources()[1]
    stale["properties"]["Notes"]["id"] = "changed"
    if step == "receipt":
        receipt["properties"]["Items"]["relation"]["database_id"] = DATABASE_ID
    if step == "primary":
        primary["properties"]["Items"]["relation"]["dual_property"][
            "synced_property_id"
        ] = "new"
        reverse["properties"]["Group"]["id"] = "new"
    if step == "related":
        reverse["properties"]["Notes"]["description"] = "changed"
    lost = httpx.ReadTimeout(PROVIDER_TEXT)
    notion.add("GET", PATH, ok(left), ok(primary))
    notion.add(
        "GET",
        OTHER_PATH,
        ok(stale if step == "before" else right),
        lost if step == "timeout" else ok(reverse),
    )
    notion.add("PATCH", PATH, lost if step == "lost" else ok(receipt))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        cross(w, left, right)
    assert exc.value.outcome == ("not_sent" if step == "before" else "unknown")
    methods = [r.method for r in notion.requests]
    assert methods.count("PATCH") == (0 if step == "before" else 1)
    assert len(methods) <= 5


@pytest.mark.parametrize(
    "edit",
    [
        lambda r: r.update(data_source_id=OTHER),
        lambda r: r.update(database_id=PAGE_ID),
        lambda r: r["dual_property"].update(synced_property_id="bad"),
        lambda r: r["dual_property"].update(synced_property_name="Wrong"),
    ],
)
def test_cross_reverse_mismatch(notion, edit):
    left, right = sources()
    result, reverse = sources(linked=True)
    edit(reverse["properties"]["Group"]["relation"])
    notion.add("GET", PATH, ok(left), ok(result))
    notion.add("GET", OTHER_PATH, ok(right), ok(reverse))
    notion.add("PATCH", PATH, ok(result))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        cross(w, left, right)
    assert exc.value.outcome == "unknown" and len(notion.requests) == 5


SUM = {
    "relation_property_id": "%3Ar",
    "rollup_property_id": "%3Au",
    "function": "sum",
}
TOTAL = {"Total": {"rollup": SUM}}


@pytest.mark.parametrize("additions", [{"Items": CROSS}, TOTAL])
def test_bulk_no_cross_source(notion, additions):
    item = bulk.UpdateSchema("schema", DATA_SOURCE_ID, Schema(source()), additions, {})
    with open_writer(token=TOKEN, min_interval_seconds=0.5) as w:
        with pytest.raises(WriteError) as exc:
            bulk.prepare(w, [item])
    assert exc.value.outcome == "not_sent" and not notion.requests


def test_bulk_formula(notion):
    raw = source()
    raw["properties"]["Score"] = prop("Score", "calc", "formula", expression=EXPRESSION)
    notion.add("GET", PATH, ok(source()), ok(raw))
    notion.add("PATCH", PATH, ok(raw))
    additions = {"Score": FORMULA}
    item = bulk.UpdateSchema("schema", DATA_SOURCE_ID, Schema(source()), additions, {})
    with open_writer(token=TOKEN, min_interval_seconds=0.5) as w:
        report = bulk.prepare(w, [item]).run(checkpoint=lambda result: True)
    assert report.results[0].outcome == "success"
    assert notion.body(1) == {"properties": additions}


def total_source(right, **changes):
    total = prop("Total", "tot", "rollup", **(SUM | changes))
    return right | {"properties": right["properties"] | {"Total": total}}


@pytest.mark.parametrize("single", [False, True])
def test_rollup_wire(notion, single):
    left, right = sources(linked=True)
    if single:
        del left["properties"]["Items"]
        rel = right["properties"]["Group"]["relation"]
        del rel["dual_property"]
        rel.update(type="single_property", single_property={}, limit=1)
    result = total_source(
        right, relation_property_name="Group", rollup_property_name="Units"
    )
    notion.add("GET", OTHER_PATH, ok(right), ok(result))
    notion.add("GET", PATH, ok(left), ok(left))
    notion.add("PATCH", OTHER_PATH, ok(total_source(right)))
    with open_writer(token=TOKEN) as w:
        assert cross(w, right, left, TOTAL).raw == result
    assert [(r.method, r.url.path) for r in notion.requests] == [
        ("GET", OTHER_PATH),
        ("GET", PATH),
        ("PATCH", OTHER_PATH),
        ("GET", OTHER_PATH),
        ("GET", PATH),
    ]
    assert notion.body(2) == {"properties": TOTAL}


@pytest.mark.parametrize(
    "changes",
    [
        {"relation_property_id": "Group"},
        {"relation_property_id": ":r"},
        {"relation_property_id": "fwd"},
        {"relation_property_id": "%3An"},
        {"rollup_property_id": "Units"},
        {"rollup_property_id": ":u"},
        {"rollup_property_id": "%3Ar"},
        {"rollup_property_id": "%3An"},
        {"function": "count"},
        {"relation_property_name": "Group"},
    ],
)
def test_rollup_invalid(notion, changes):
    left, right = sources(linked=True)
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        cross(w, right, left, {"Total": {"rollup": SUM | changes}})
    assert exc.value.outcome == "not_sent" and not notion.requests


@pytest.mark.parametrize(
    "edit",
    [
        lambda a, b: a.update(data_source_id=PAGE_ID),
        lambda a, b: b.update(database_id=PAGE_ID),
        lambda a, b: a["dual_property"].update(synced_property_id=":r"),
        lambda a, b: b["dual_property"].update(synced_property_id="bad"),
        lambda a, b: a["dual_property"].update(synced_property_name="Wrong"),
    ],
)
def test_rollup_bad_pair(notion, edit):
    left, right = sources(linked=True)
    edit(
        left["properties"]["Items"]["relation"],
        right["properties"]["Group"]["relation"],
    )
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        cross(w, right, left, TOTAL)
    assert exc.value.outcome == "not_sent" and not notion.requests


def competing_claim(side, match):
    origin = sources(linked=True)[side]
    link = origin["properties"]["Items" if side == 0 else "Group"]
    pair = link["relation"]["dual_property"]
    if match == "name":
        pair["synced_property_id"] = "unrelated"
    elif match != "both":
        pair["synced_property_name"] = "Unrelated"
        if match == "alias":
            pair["synced_property_id"] = ":r" if side == 0 else "%66wd"
    return link | {"name": "Competing", "id": "extra"}


@pytest.mark.parametrize("side", [0, 1])
@pytest.mark.parametrize("match", ["both", "name", "id", "alias"])
def test_rollup_competing_claim(notion, side, match):
    left, right = sources(linked=True)
    (left, right)[side]["properties"]["Competing"] = competing_claim(side, match)
    result = total_source(right)
    notion.add("GET", OTHER_PATH, ok(right), ok(result))
    notion.add("GET", PATH, ok(left), ok(left))
    notion.add("PATCH", OTHER_PATH, ok(result))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        cross(w, right, left, TOTAL)
    assert exc.value.outcome == "not_sent" and not notion.requests


@pytest.mark.parametrize("side", [0, 1])
@pytest.mark.parametrize("match", ["name", "id", "alias"])
def test_cross_competing_claim(notion, side, match):
    before = sources()
    after = sources(linked=True)
    claim = competing_claim(side, match)
    for snapshots in (before, after):
        snapshots[side]["properties"]["Competing"] = claim
    notion.add("GET", PATH, ok(before[0]), ok(after[0]))
    notion.add("GET", OTHER_PATH, ok(before[1]), ok(after[1]))
    notion.add("PATCH", PATH, ok(after[0]))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        cross(w, *before)
    if match == "name":
        assert exc.value.outcome == "not_sent" and not notion.requests
    else:
        assert exc.value.outcome == "unknown"
        assert [r.method for r in notion.requests].count("PATCH") == 1
        assert notion.body(2) == {"properties": {"Items": CROSS}}


def test_rollup_single_with_claimed_reverse(notion):
    left, right = sources(linked=True)
    link = right["properties"]["Group"]["relation"]
    del link["dual_property"]
    link.update(type="single_property", single_property={}, limit=1)
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        cross(w, right, left, TOTAL)
    assert exc.value.outcome == "not_sent" and not notion.requests


@pytest.mark.parametrize("receipt", [False, True])
@pytest.mark.parametrize(
    "changes",
    [
        {"function": "average"},
        {"relation_property_id": ":r"},
        {"rollup_property_id": ":u"},
        {"relation_property_name": "Items"},
        {"rollup_property_name": "Notes"},
    ],
)
def test_rollup_bad_binding(notion, receipt, changes):
    left, right = sources(linked=True)
    good, bad = total_source(right), total_source(right, **changes)
    notion.add("GET", OTHER_PATH, ok(right), ok(good if receipt else bad))
    notion.add("GET", PATH, ok(left), ok(left))
    notion.add("PATCH", OTHER_PATH, ok(bad if receipt else good))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        cross(w, right, left, TOTAL)
    assert exc.value.outcome == "unknown"
    assert [r.method for r in notion.requests].count("PATCH") == 1


@pytest.mark.parametrize("before", [True, False])
def test_rollup_related_drift(notion, before):
    left, right = sources(linked=True)
    drift, _ = sources(linked=True)
    drift["properties"]["Units"]["number"]["format"] = "percent"
    notion.add("GET", OTHER_PATH, ok(right), ok(total_source(right)))
    notion.add("GET", PATH, ok(drift if before else left), ok(drift))
    notion.add("PATCH", OTHER_PATH, ok(total_source(right)))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        cross(w, right, left, TOTAL)
    assert exc.value.outcome == ("not_sent" if before else "unknown")
    assert len(notion.requests) == (2 if before else 5)


def typed_source(options=OPTIONS):
    raw = source()
    raw["properties"]["Quantity"] = prop("Quantity", "qty", "number", format="number")
    raw["properties"]["Priority"] = prop(
        "Priority",
        "pri",
        "select",
        options=[
            dict(item, id=f"opt{i}", color="default") for i, item in enumerate(options)
        ],
    )
    return raw


def add_typed(w, additions=TYPED):
    return w.update_schema(
        DATA_SOURCE_ID, expected=Schema(source()), additions=additions, updates={}
    )


@pytest.mark.parametrize("count", [2, 1000])
def test_typed_wire(notion, count):
    options = OPTIONS if count == 2 else [{"name": str(i)} for i in range(count)]
    additions = {"Quantity": NUMBER, "Priority": {"select": {"options": options}}}
    result = typed_source(options) | {"request_id": "readback"}
    notion.add("GET", PATH, ok(source()), ok(result))
    notion.add("PATCH", PATH, ok(typed_source(options)))
    with open_writer(token=TOKEN) as w:
        assert add_typed(w, additions).raw == result
    assert [r.method for r in notion.requests] == ["GET", "PATCH", "GET"]
    assert notion.body(1) == {"properties": additions}


@pytest.mark.parametrize(
    "options",
    [
        [],
        None,
        tuple(OPTIONS),
        ["Low"],
        [{"name": str(i)} for i in range(1001)],
        [{"name": "Low", "id": "given"}],
        [{"name": "Low", "color": "red"}],
        *[[{"name": name}] for name in (None, "", " Low", "Low ", "A,B", "x" * 2001)],
        *[[{"name": "Low"}, {"name": name}] for name in ("Low", "LOW", " low ")],
        [{"name": "Very low"}, {"name": "Very  low"}],
    ],
)
def test_invalid_select_options(notion, options):
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        add_typed(w, {"Priority": {"select": {"options": options}}})
    assert exc.value.outcome == "not_sent" and not notion.requests


def test_existing_select_not_editable(notion):
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.update_schema(
            DATA_SOURCE_ID,
            expected=Schema(typed_source()),
            additions={},
            updates={"pri": SELECT},
        )
    assert exc.value.outcome == "not_sent" and not notion.requests


def test_typed_preflight_drift(notion):
    drift = source()
    drift["properties"]["Notes"]["id"] = "changed"
    notion.add("GET", PATH, ok(drift))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        add_typed(w)
    assert exc.value.outcome == "not_sent"
    assert [r.method for r in notion.requests] == ["GET"]


@pytest.mark.parametrize("step", ["receipt", "readback"])
@pytest.mark.parametrize(
    "edit",
    [
        lambda p, opts: p["Quantity"]["number"].update(format="percent"),
        lambda p, opts: p["Quantity"]["number"].clear(),
        lambda p, opts: p.update(Priority=prop("Priority", "pri", "rich_text")),
        lambda p, opts: p["Notes"].update(description="changed"),
        lambda p, opts: p["Priority"].update(id="qty"),
        lambda p, opts: opts.reverse(),
        lambda p, opts: opts.pop(),
        lambda p, opts: opts.append({"name": "Extra", "id": "extra"}),
        lambda p, opts: opts[0].update(name="low"),
        lambda p, opts: opts[0].pop("id"),
        lambda p, opts: opts[0].update(id="opt1"),
        lambda p, opts: opts[0].update(id="%6Fpt1"),
        lambda p, opts: opts[0].update(id="bad id"),
    ],
)
def test_typed_mismatch(notion, step, edit):
    receipt, readback = typed_source(), typed_source()
    props = (receipt if step == "receipt" else readback)["properties"]
    edit(props, props["Priority"]["select"]["options"])
    notion.add("GET", PATH, ok(source()), ok(readback))
    notion.add("PATCH", PATH, ok(receipt))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        add_typed(w)
    assert exc.value.outcome == "unknown"
    assert [r.method for r in notion.requests] == ["GET", "PATCH", "GET"][
        : 2 if step == "receipt" else 3
    ]


def test_typed_swapped_option_ids(notion):
    readback = typed_source()
    first, second = readback["properties"]["Priority"]["select"]["options"]
    first["id"], second["id"] = second["id"], first["id"]
    notion.add("GET", PATH, ok(source()), ok(readback))
    notion.add("PATCH", PATH, ok(typed_source()))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        add_typed(w)
    assert exc.value.outcome == "unknown"
    assert [r.method for r in notion.requests] == ["GET", "PATCH", "GET"]


def change(w, before=None):
    return w.update_schema(
        DATA_SOURCE_ID,
        expected=Schema(source() if before is None else before),
        additions={"Summary": TEXT | {"description": "short"}, "Forward": PAIR},
        updates={"%3An": {"name": "Memo"}, **status(NEW, MOVE)},
    )


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_wire(notion, version):
    result = after() | {"request_id": "readback"}
    notion.add("GET", PATH, ok(source() | {"last_edited_time": "later"}), ok(result))
    notion.add("PATCH", PATH, ok(after()))
    with open_writer(token=TOKEN, notion_version=version) as w:
        assert change(w).raw == result
    assert [r.method for r in notion.requests] == ["GET", "PATCH", "GET"]
    assert all(r.headers["Notion-Version"] == version for r in notion.requests)
    assert notion.body(1) == {
        "properties": {
            "Summary": TEXT | {"description": "short"},
            "Forward": PAIR,
            "%3An": {"name": "Memo"},
            **status({"id": "local"}, MOVE, NEW),
        }
    }


@pytest.mark.parametrize(
    "adds,updates",
    [
        ({}, {}),
        ({"Name": TEXT}, {}),
        ({":n": TEXT}, {}),
        ({"%3an": TEXT}, {}),
        ({"Forward": PAIR, "Other": TEXT}, {}),
        ({"Other": PAIR}, {}),
        ({"Forward": {"relation": PAIR["relation"] | {"data_source_id": PAGE_ID}}}, {}),
        ({"x": TEXT | {"description": None}}, {}),
        ({"x": TEXT | {"auth": TOKEN}}, {}),
        ({"x": TEXT | {"description": TOKEN}}, {}),
        ({"x": TEXT | {"description": "z" * 500_001}}, {}),
        ({}, status(NEW | {"name": "custom"})),
        ({}, status(NEW | {"description": None})),
        ({}, status(NEW | {"is_default": True})),
        ({}, status(NEW | {"color": None})),
        ({}, status(NEW | {"group": None})),
        ({"x": None}, {}),
        ({"x": {"number": {}}}, {}),
        ({"x": {"number": {"format": "percent"}}}, {}),
        ({"x": NUMBER | {"id": "given"}}, {}),
        ({"x": SELECT | {"description": "extra"}}, {}),
        ({"x": {"select": {"options": OPTIONS, "extra": True}}}, {}),
        ({":n": NUMBER}, {}),
        ({"x": SELECT, "X": NUMBER}, {}),
        ({"x": TEXT}, {"%3An": {"name": "x"}}),
        ({}, {"Notes": {"name": "X"}}),
        ({}, {":n": {"description": "x"}}),
        ({}, {"title": {"name": "x"}}),
        ({}, {"%3An": {"description": None}}),
        ({}, {"%3An": {"name": "State"}}),
        ({}, {"%3An": {"number": {}}}),
        ({}, status()),
        ({}, status(NEW, NEW)),
        ({}, status(MOVE, MOVE)),
        ({}, status(NEW | {"name": " CUSTOM "})),
        ({}, status(NEW | {"group": "Other"})),
        ({}, status(MOVE | {"name": "rename"})),
        ({}, status(MOVE | {"id": "missing"})),
        ({}, status(MOVE | {"color": "red_background"})),
        ({}, status({"id": "work"})),
        ({}, status(*[NEW | {"name": str(i)} for i in range(999)])),
        ({}, {"%3AS": {"status": {"groups": [], "options": [NEW]}}}),
    ],
)
def test_invalid_local(notion, adds, updates):
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.update_schema(
            DATA_SOURCE_ID, expected=Schema(source()), additions=adds, updates=updates
        )
    assert exc.value.outcome == "not_sent" and not notion.requests
    assert exc.value.__context__ is None


@pytest.mark.parametrize(
    "edit",
    [
        lambda s: s.update(in_trash=True),
        lambda s: s.update(description="é" * 250_000),
        lambda s: s.update(id=PAGE_ID),
        lambda s: s.pop("parent"),
        lambda s: s.update(has_more=True),
        lambda s: s.update(partial=True),
        lambda s: s.update(is_partial=0),
        lambda s: s["properties"]["State"]["status"].pop("default_option"),
        lambda s: s["properties"]["State"]["status"].update(default_option="work"),
        lambda s: s["properties"]["State"]["status"].update(default_option=False),
        lambda s: s["properties"]["State"]["status"].update(default_option_id="local"),
        lambda s: s["properties"]["State"]["status"].update(
            default_option=None, default_option_id="work"
        ),
        lambda s: s["properties"]["Name"].update(id=":n"),
        lambda s: s["properties"]["State"]["status"]["groups"][0]["option_ids"].append(
            "work"
        ),
        lambda s: s["properties"]["State"]["status"]["groups"][0].pop("option_ids"),
    ],
)
def test_incomplete_expected(notion, edit):
    raw = source()
    edit(raw)
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.update_schema(
            DATA_SOURCE_ID, expected=Schema(raw), additions={}, updates=status(NEW)
        )
    assert exc.value.outcome == "not_sent" and not notion.requests


@pytest.mark.parametrize(
    "edit",
    [
        lambda p: p["Summary"].update(id="%4Eame"),
        lambda p: p["Other"]["relation"].update(single_property={}),
        lambda p: p["State"]["status"]["options"][2].update(is_default=True),
        lambda p: p["State"]["status"]["options"][2].update(group="Complete"),
    ],
)
def test_contradictions_even_if_receipt_and_readback_agree(notion, edit):
    raw = after()
    edit(raw["properties"])
    notion.add("GET", PATH, ok(source()), ok(raw))
    notion.add("PATCH", PATH, ok(raw))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        change(w)
    assert exc.value.outcome == "unknown"
    assert [r.method for r in notion.requests] == ["GET", "PATCH"]


@pytest.mark.parametrize("step", ["receipt", "after"])
@pytest.mark.parametrize("side", ["Forward", "Other"])
@pytest.mark.parametrize("database", [None, PAGE_ID])
def test_relation_database(notion, step, side, database):
    stages = {"receipt": after(), "after": after()}
    relation = stages[step]["properties"][side]["relation"]
    if database is None:
        del relation["database_id"]
    else:
        relation["database_id"] = database
    notion.add("GET", PATH, ok(source()), ok(stages["after"]))
    notion.add("PATCH", PATH, ok(stages["receipt"]))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        change(w)
    assert exc.value.outcome == "unknown"
    assert [r.method for r in notion.requests] == ["GET", "PATCH", "GET"][
        : 2 if step == "receipt" else 3
    ]


@pytest.mark.parametrize("default", [None, "Doing"])
def test_same_property_alias(notion, default):
    before, result = source(), source()
    for raw in (before, result):
        raw.update(partial=False, is_partial=False)
        props = raw["properties"]
        state = props.pop("State")
        state.update(id="status", name="Status")
        state["status"]["default_option"] = default
        props["Status"] = state
    result["properties"]["Status"]["status"]["options"][0]["color"] = "blue"
    notion.add("GET", PATH, ok(before), ok(result))
    notion.add("PATCH", PATH, ok(result))
    with open_writer(token=TOKEN) as w:
        readback = w.update_schema(
            DATA_SOURCE_ID,
            expected=Schema(before),
            additions={},
            updates={
                "status": {"status": {"options": [{"id": "local", "color": "blue"}]}}
            },
        )
    assert readback.raw == result
    assert list(notion.body(1)["properties"]) == ["status"]


@pytest.mark.parametrize("reordered", [None, "receipt", "after"])
def test_retained_group_order(notion, reordered):
    stages = {"before": source(), "receipt": after(), "after": after()}
    for step, raw in stages.items():
        config = raw["properties"]["State"]["status"]
        config["options"].insert(0, {"id": "extra", "name": "Local", "color": "red"})
        ids = ["extra", "local"]
        if step == reordered:
            ids.reverse()
        if step != "before":
            ids.insert(1, "new2")
        config["groups"][0]["option_ids"] = ids
    notion.add("GET", PATH, ok(stages["before"]), ok(stages["after"]))
    notion.add("PATCH", PATH, ok(stages["receipt"]))
    with open_writer(token=TOKEN) as w:
        if reordered is None:
            assert change(w, stages["before"]).raw == stages["after"]
        else:
            with pytest.raises(WriteError) as exc:
                change(w, stages["before"])
            assert exc.value.outcome == "unknown"
    assert [r.method for r in notion.requests] == ["GET", "PATCH", "GET"][
        : 2 if reordered == "receipt" else 3
    ]


def test_preflight_denied(notion):
    notion.add("GET", PATH, error(403, "restricted_resource"))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        change(w)
    assert exc.value.outcome == "not_sent"
    assert [r.method for r in notion.requests] == ["GET"]


@pytest.mark.parametrize(
    "edit",
    [
        lambda r: r.update(dual_property={}),
        lambda r: r["dual_property"].update(synced_property_id="rev"),
        lambda r: r["dual_property"].update(synced_property_name="Memo"),
        lambda r: r.update(data_source_id=PAGE_ID),
        lambda r: r.update(database_id=PAGE_ID),
        lambda r: (
            r.pop("dual_property"),
            r.update(type="single_property", single_property={}),
        ),
    ],
)
def test_invalid_existing_self_relation(notion, edit):
    raw = after()
    edit(raw["properties"]["Other"]["relation"])
    notion.add("GET", PATH, ok(raw))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.update_schema(
            DATA_SOURCE_ID, expected=Schema(raw), additions={"More": TEXT}, updates={}
        )
    assert exc.value.outcome == "not_sent" and not notion.requests


@pytest.mark.parametrize(
    "target,database",
    [
        (DATA_SOURCE_ID, DATABASE_ID),
        (DATA_SOURCE_ID, PAGE_ID),
        (PAGE_ID, DATA_SOURCE_ID),
    ],
)
def test_existing_single_relation(notion, target, database):
    raw = source()
    raw["properties"]["Link"] = prop(
        "Link",
        "link1",
        "relation",
        data_source_id=target,
        database_id=database,
        type="single_property",
        single_property={},
    )
    result = {
        **raw,
        "properties": raw["properties"] | {"More": prop("More", "m1", "rich_text")},
    }
    notion.add("GET", PATH, ok(raw), ok(result))
    notion.add("PATCH", PATH, ok(result))
    with open_writer(token=TOKEN) as w:

        def apply():
            return w.update_schema(
                DATA_SOURCE_ID,
                expected=Schema(raw),
                additions={"More": TEXT},
                updates={},
            )

        if target == DATA_SOURCE_ID and database != DATABASE_ID:
            with pytest.raises(WriteError) as exc:
                apply()
            assert exc.value.outcome == "not_sent" and not notion.requests
        else:
            assert apply().raw == result


def test_existing_self_relation(notion):
    result = after()
    result["properties"]["More"] = prop("More", "more1", "rich_text")
    notion.add("GET", PATH, ok(after()), ok(result))
    notion.add("PATCH", PATH, ok(result))
    with open_writer(token=TOKEN) as w:
        assert (
            w.update_schema(
                DATA_SOURCE_ID,
                expected=Schema(after()),
                additions={"More": TEXT},
                updates={},
            ).raw
            == result
        )


@pytest.mark.parametrize("swap", [False, True])
def test_interleaved_status_options(notion, swap):
    second = NEW | {"name": "Second"}
    receipt, readback = source(), source()
    for raw in (receipt, readback):
        config = raw["properties"]["State"]["status"]
        local, work = config["options"]
        first = NEW | {"id": "first"}
        other = second | {"id": "second"}
        if raw is receipt:
            config["options"] = [local, other, work, first]
        else:
            if swap:
                first["id"], other["id"] = other["id"], first["id"]
            config["options"] = [first, work, other, local]
        config["groups"][0]["option_ids"].extend(["first", "second"])
    notion.add("GET", PATH, ok(source()), ok(readback))
    notion.add("PATCH", PATH, ok(receipt))
    with open_writer(token=TOKEN) as w:

        def apply():
            return w.update_schema(
                DATA_SOURCE_ID,
                expected=Schema(source()),
                additions={},
                updates=status(NEW, second),
            )

        if swap:
            with pytest.raises(WriteError) as exc:
                apply()
            assert exc.value.outcome == "unknown"
        else:
            assert apply().raw == readback
    assert [r.method for r in notion.requests] == ["GET", "PATCH", "GET"]


def test_reordered_preflight_keeps_patch_order(notion):
    fresh = source()
    fresh["properties"]["State"]["status"]["options"].reverse()
    notion.add("GET", PATH, ok(fresh), ok(after()))
    notion.add("PATCH", PATH, ok(after()))
    expected = source()
    with open_writer(token=TOKEN) as w:
        assert change(w, expected).raw == after()
    assert expected == source()
    assert notion.body(1)["properties"]["%3AS"]["status"]["options"] == [
        {"id": "local"},
        MOVE,
        NEW,
    ]


@pytest.mark.parametrize("step", ["before", "receipt", "after"])
@pytest.mark.parametrize(
    "drift",
    [
        None,
        lambda s: s["options"][0].update(description="changed"),
        lambda s: s["groups"].reverse(),
        lambda s: s["groups"][0]["option_ids"].reverse(),
        lambda s: s["groups"][1]["option_ids"].append(
            s["groups"][0]["option_ids"].pop()
        ),
        lambda s: s.update(default_option="Custom"),
    ],
)
def test_untouched_status(notion, step, drift):
    stages = {"before": after(), "receipt": after(), "after": after()}
    for key in ("receipt", "after"):
        stages[key]["properties"]["Memo"]["description"] = "changed"
    config = stages[step]["properties"]["State"]["status"]
    config["options"].reverse()
    if drift:
        drift(config)
    notion.add("GET", PATH, ok(stages["before"]), ok(stages["after"]))
    notion.add("PATCH", PATH, ok(stages["receipt"]))
    with open_writer(token=TOKEN) as w:

        def apply():
            return w.update_schema(
                DATA_SOURCE_ID,
                expected=Schema(after()),
                additions={},
                updates={"%3An": {"description": "changed"}},
            )

        if drift:
            with pytest.raises(WriteError) as exc:
                apply()
            assert exc.value.outcome == ("not_sent" if step == "before" else "unknown")
            assert len(notion.requests) == list(stages).index(step) + 1
        else:
            assert apply().raw == stages["after"]


def test_description_only_retains_local_fields(notion):
    raw = source()
    raw["properties"]["Notes"]["description"] = "changed"
    notion.add("GET", PATH, ok(source()), ok(raw))
    notion.add("PATCH", PATH, ok(raw))
    delta = {"%3An": {"description": "changed"}}
    with open_writer(token=TOKEN) as w:
        result = w.update_schema(
            DATA_SOURCE_ID, expected=Schema(source()), additions={}, updates=delta
        )
    assert result.raw == raw
    assert notion.body(1) == {"properties": delta}


@pytest.mark.parametrize("step", ["before", "receipt", "after"])
@pytest.mark.parametrize(
    "edit",
    [
        lambda s: s.update(id=PAGE_ID),
        lambda s: s.update(archived=True),
        lambda s: s.update(next_cursor="more"),
        lambda s: s["parent"].update(database_id=PAGE_ID),
        lambda s: s["properties"].pop("Name"),
        lambda s: s["properties"]["Name"].update(description="drift"),
        lambda s: s.update(partial=True),
        lambda s: s.update(is_partial=True),
        lambda s: s.update(partial=None),
        lambda s: s["properties"]["State"]["status"].update(default_option="Custom"),
        lambda s: s["properties"]["State"]["status"].pop("default_option"),
        lambda s: s["properties"]["State"]["status"]["groups"][0].update(id="changed"),
        lambda s: s["properties"]["State"]["status"]["options"][0].update(color="pink"),
        lambda s: s["properties"]["State"]["status"]["options"][0].pop("description"),
        lambda s: s["properties"]["State"]["status"]["groups"][0]["option_ids"].remove(
            "local"
        ),
    ],
)
def test_drift(notion, step, edit):
    stages = {"before": source(), "receipt": after(), "after": after()}
    edit(stages[step])
    notion.add("GET", PATH, ok(stages["before"]), ok(stages["after"]))
    notion.add("PATCH", PATH, ok(stages["receipt"]))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        change(w)
    assert exc.value.outcome == ("not_sent" if step == "before" else "unknown")
    assert [r.method for r in notion.requests] == ["GET", "PATCH", "GET"][
        : list(stages).index(step) + 1
    ]


@pytest.mark.parametrize(
    "edit",
    [
        lambda p: p["Other"]["relation"]["dual_property"].update(
            synced_property_id="rev"
        ),
        lambda p: p["Forward"]["relation"]["dual_property"].pop("synced_property_name"),
        lambda p: p["Forward"]["relation"].update(data_source_id=PAGE_ID),
        lambda p: p["Other"].update(id="fwd"),
        lambda p: p.pop("Other"),
        lambda p: p["Summary"].pop("description"),
        lambda p: p["Memo"].update(id="new"),
        lambda p: p["State"]["status"]["options"][1].update(color="gray"),
        lambda p: p["State"]["status"]["options"][2].update(name="different"),
    ],
)
def test_bad_readback(notion, edit):
    raw = after()
    edit(raw["properties"])
    notion.add("GET", PATH, ok(source()), ok(raw))
    notion.add("PATCH", PATH, ok(after()))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        change(w)
    assert exc.value.outcome == "unknown"
    assert [r.method for r in notion.requests] == ["GET", "PATCH", "GET"]


@pytest.mark.parametrize(
    "reply,outcome",
    [
        (error(400, "validation_error"), "rejected"),
        (httpx.ReadTimeout(PROVIDER_TEXT), "unknown"),
        (error(503), "unknown"),
        (ok(after()), "unknown"),
    ],
)
def test_no_replay(notion, reply, outcome):
    notion.add("GET", PATH, ok(source()), error(403, "restricted_resource"))
    notion.add("PATCH", PATH, reply)
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        change(w)
    assert exc.value.outcome == outcome
    assert exc.value.__context__ is exc.value.__cause__ is None
    for value in (TOKEN, PROVIDER_TEXT, "private title"):
        assert value not in f"{exc.value!r} {vars(exc.value)}"
    assert [r.method for r in notion.requests].count("PATCH") == 1
