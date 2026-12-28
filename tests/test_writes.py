"""Exercise the real SDK against the socket-guarded fake."""

import inspect
import logging
from typing import Any, Never

import httpx
import pytest

import notion_core
from notion_core import _reader, writes
from notion_core.writes import WriteError, Writer, open_writer
from tests.fake_notion import (
    DATA_SOURCE_ID,
    PAGE_ID,
    PROVIDER_TEXT,
    TOKEN,
    FakeClock,
    FakeNotion,
    error,
    ok,
    page,
)

PARENT = {"page_id": PAGE_ID}
PROPERTIES = {"title": {"title": [{"text": {"content": "private title"}}]}}


@pytest.fixture(autouse=True)
def wire(notion: FakeNotion, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = clock.runtime(httpx.MockTransport(notion.handler))
    monkeypatch.setattr(_reader, "_runtime", lambda: runtime)


def clean(exc: WriteError) -> None:
    assert exc.__context__ is exc.__cause__ is None
    text = f"{exc} {exc!r} {vars(exc)}"
    for value in (TOKEN, PROVIDER_TEXT, "https://", "private title"):
        assert value not in text


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_template_can_still_be_blank(notion, version):
    parent = {"data_source_id": DATA_SOURCE_ID}
    result: dict[str, Any] = page() | {"parent": parent, "properties": {}}
    notion.add("POST", "/v1/pages", ok(result))
    notion.add("GET", f"/v1/pages/{result['id']}", ok(result))
    with open_writer(token=TOKEN, notion_version=version) as w:
        assert (
            w.create_page(parent=parent, raw_properties={}, template_id=PAGE_ID)
            == result
        )
    (request,) = notion.requests
    with notion_core.open_reader(token=TOKEN, notion_version=version) as r:
        assert r.get_page(result["id"])["properties"] == {}
    assert [r.method for r in notion.requests] == ["POST", "GET"]
    assert request.headers["Notion-Version"] == version
    assert notion.body(0) == {
        "parent": parent,
        "properties": {},
        "template": {"type": "template_id", "template_id": PAGE_ID},
    }


@pytest.mark.parametrize(
    "parent,template,children",
    [
        (PARENT, PAGE_ID, None),
        ({"data_source_id": DATA_SOURCE_ID}, PAGE_ID, []),
        (
            {"data_source_id": DATA_SOURCE_ID},
            PAGE_ID,
            [{"type": "divider", "divider": {}}],
        ),
        ({"data_source_id": DATA_SOURCE_ID}, DATA_SOURCE_ID, None),
        ({"data_source_id": DATA_SOURCE_ID}, "", None),
    ],
)
def test_invalid_template(notion, parent, template, children):
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.create_page(
            parent=parent, raw_properties={}, template_id=template, children=children
        )
    clean(exc.value)
    assert exc.value.outcome == "not_sent" and not notion.requests


@pytest.mark.parametrize(
    "changes",
    [
        {"id": PAGE_ID},
        {"id": DATA_SOURCE_ID},
        {"parent": None},
        {"parent": PARENT},
        {"has_more": True},
        {"parent": {"data_source_id": DATA_SOURCE_ID, "database_id": PAGE_ID}},
    ],
)
def test_bad_template_receipt(notion, changes):
    parent = {"data_source_id": DATA_SOURCE_ID}
    notion.add("POST", "/v1/pages", ok(page() | {"parent": parent} | changes))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.create_page(parent=parent, raw_properties={}, template_id=PAGE_ID)
    assert exc.value.outcome == "unknown" and len(notion.requests) == 1


@pytest.mark.parametrize(
    "method,positional,keywords",
    [
        (
            Writer.create_database,
            [],
            ["parent_page_id", "title", "initial_data_source"],
        ),
        (Writer.create_view, [], ["database_id", "data_source_id", "raw_view"]),
        (
            Writer.create_linked_view,
            [],
            ["parent_page_id", "data_source_id", "raw_view", "after_block_id"],
        ),
        (Writer.update_view, ["view_id"], ["raw_changes"]),
        (
            Writer.update_schema,
            ["data_source_id"],
            ["expected", "additions", "updates", "related"],
        ),
    ],
)
def test_provisioning_signatures(method, positional, keywords):
    params = inspect.signature(method).parameters
    assert list(params) == ["self", *positional, *keywords]
    for name, param in params.items():
        optional = name in {"after_block_id", "related"}
        default = None if optional else inspect.Parameter.empty
        assert param.default is default
        assert param.kind is (
            inspect.Parameter.KEYWORD_ONLY
            if name in keywords
            else inspect.Parameter.POSITIONAL_OR_KEYWORD
        )


def test_raw_property_nested_key_conversion(notion):
    notion.add("POST", "/v1/pages", ok(page()))
    with open_writer(token=TOKEN) as writer:
        writer.create_page(parent=PARENT, raw_properties={"x": {1: True}})
    assert notion.body(0)["properties"] == {"x": {"1": True}}


def test_public_surface() -> None:
    assert sorted(writes.__all__) == [
        "Session",
        "UploadStream",
        "WriteError",
        "Writer",
        "open_session",
        "open_writer",
    ]
    assert not any(hasattr(notion_core, name) for name in writes.__all__)
    assert not hasattr(notion_core.Reader, "create_page")
    assert not hasattr(notion_core.Reader, "update_page_properties")
    assert {n for n in dir(Writer) if not n.startswith("_")} == {
        "close",
        "counters",
        "append_children",
        "update_block",
        "set_page_in_trash",
        "create_page",
        "create_database",
        "create_view",
        "create_linked_view",
        "update_view",
        "update_schema",
        "update_page_properties",
        "upload_file",
        "update_page_cover",
    }
    update = inspect.signature(Writer.update_page_properties).parameters
    assert list(update) == ["self", "page_id", "raw_properties"]
    assert update["raw_properties"].kind == inspect.Parameter.KEYWORD_ONLY
    for factory in (open_writer, Writer):
        params = inspect.signature(factory).parameters
        assert list(params) == [
            "token",
            "notion_version",
            "timeout_seconds",
            "min_interval_seconds",
            "on_request",
            "request_budget",
            "shared_pacer",
        ]
        assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in params.values())
        for name in ("on_request", "request_budget", "shared_pacer"):
            assert params[name].default is None
    params = inspect.signature(Writer.create_page).parameters
    assert list(params) == [
        "self",
        "parent",
        "raw_properties",
        "children",
        "template_id",
    ]
    assert params["template_id"].default is None
    assert params["children"].default is None
    for name in ("append_children", "update_block", "set_page_in_trash"):
        assert not hasattr(notion_core.Reader, name)
    assert all(
        params[k].kind == inspect.Parameter.KEYWORD_ONLY for k in list(params)[1:]
    )


@pytest.mark.parametrize(
    "key,uid,options",
    [
        ("page_id", PAGE_ID, {}),
        ("data_source_id", DATA_SOURCE_ID, {"notion_version": "2026-12-01"}),
    ],
)
def test_create(notion, clock, key, uid, options):
    parent = {key: uid.replace("-", "").upper()}
    result = {**page(), "parent": {"type": key, key: uid}, "extra": True}
    notion.add("POST", "/v1/pages", ok(result, status=201), ok(page()))
    with open_writer(
        token=TOKEN, timeout_seconds=2, min_interval_seconds=0.5, **options
    ) as writer:
        assert isinstance(writer, Writer) and TOKEN not in repr(writer)
        assert not notion.requests
        assert writer.create_page(parent=parent, raw_properties=PROPERTIES) == result
        assert len(notion.requests) == 1
        assert writer.create_page(parent=parent, raw_properties={}) == page()
    assert clock.sleeps == [0.5]
    first, second = notion.requests
    assert str(first.url) == "https://api.notion.com/v1/pages"
    assert first.headers["Authorization"] == f"Bearer {TOKEN}"
    assert first.headers["Notion-Version"] == options.get(
        "notion_version", "2025-09-03"
    )
    assert set(second.extensions["timeout"].values()) == {2}
    assert notion.body(0) == {"parent": parent, "properties": PROPERTIES}
    assert notion.body(1)["properties"] == {}
    writer.close()
    with pytest.raises(WriteError) as caught:
        writer.create_page(parent=parent, raw_properties={})
    assert (caught.value.kind, caught.value.outcome) == ("closed", "not_sent")


@pytest.mark.parametrize(
    "options",
    [
        dict(token=""),
        dict(notion_version="bad"),
        dict(timeout_seconds=0),
        dict(min_interval_seconds=86401),
    ],
)
def test_options(options):
    with pytest.raises(WriteError) as caught:
        open_writer(**{"token": TOKEN, **options})
    clean(caught.value)
    assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")


@pytest.mark.parametrize(
    "parent,props",
    [
        (None, {}),
        ({}, {}),
        ({"database_id": PAGE_ID}, {}),
        ({**PARENT, "data_source_id": DATA_SOURCE_ID}, {}),
        ({**PARENT, "auth": TOKEN}, {}),
        ({"page_id": TOKEN}, {}),
        (PARENT, []),
        (PARENT, {"x": object()}),
        (PARENT, {"x": {"a": float("nan")}}),
        (PARENT, {"x": {"number": float("inf")}}),
        (PARENT, {"x": {"title": [{"text": {"content": "\ud800"}}]}}),
        (PARENT, {"x": {"nested": [{1: True, "1": False}]}}),
        (PARENT, {1: {}}),
        (PARENT, {"x": None}),
    ],
)
def test_invalid(notion, parent, props):
    with open_writer(token=TOKEN) as writer, pytest.raises(WriteError) as caught:
        writer.create_page(parent=parent, raw_properties=props)
    clean(caught.value)
    assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
    assert not notion.requests


@pytest.mark.parametrize(
    "status,code,kind,outcome",
    [
        (429, "rate_limited", "limited", "rejected"),
        (429, "public_api_request_blocked", "blocked", "rejected"),
        (409, "conflict_error", "transient", "rejected"),
        (400, "rate_limited", "limited", "rejected"),
        (400, "validation_error", "invalid", "rejected"),
        (403, TOKEN, "denied", "rejected"),
        (503, "service_unavailable", "transient", "unknown"),
        (529, "rate_limited", "limited", "unknown"),
        (408, None, "fatal", "unknown"),
        (307, None, "fatal", "unknown"),
    ],
)
@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_rejection(notion, clock, caplog, status, code, kind, outcome, method):
    caplog.set_level(logging.DEBUG)
    notion.add(
        method,
        "/v1/pages" if method == "POST" else f"/v1/pages/{PAGE_ID}",
        error(
            status,
            code,
            headers={"Retry-After": "12", "Location": "https://example.invalid"},
        ),
    )
    with open_writer(token=TOKEN) as writer, pytest.raises(WriteError) as caught:
        if method == "POST":
            writer.create_page(parent=PARENT, raw_properties=PROPERTIES)
        else:
            writer.update_page_properties(PAGE_ID, raw_properties=PROPERTIES)
    exc = caught.value
    assert "creation" not in str(exc)
    clean(exc)
    assert (exc.status, exc.kind, exc.outcome) == (status, kind, outcome)
    assert exc.code == (None if code == TOKEN else code)
    assert exc.retry_after == 12
    assert len(notion.requests) == 1 and not clock.sleeps
    assert not any(x in caplog.text for x in (TOKEN, PROVIDER_TEXT, "private title"))
    assert not any(r.name.startswith("notion_core.sdk") for r in caplog.records)


@pytest.mark.parametrize(
    "reply",
    [
        httpx.ReadTimeout(TOKEN),
        httpx.WriteError(PROVIDER_TEXT),
        RuntimeError(TOKEN),
        httpx.Response(200, content=TOKEN),
        ok(None),
        ok({"object": "page"}),
        *(ok({**page(), "id": v}) for v in (None, 1, "", "  ")),
        ok({**page(), "object": "block"}),
        ok({**page(), "request_status": {"type": "incomplete"}}),
        *(
            ok({**page(), "parent": v})
            for v in (
                None,
                {},
                {"page_id": DATA_SOURCE_ID},
                {"data_source_id": PAGE_ID},
                {**PARENT, "type": "workspace"},
                {**PARENT, "data_source_id": DATA_SOURCE_ID},
            )
        ),
    ],
)
def test_unknown(notion, reply):
    notion.add("POST", "/v1/pages", reply)
    with open_writer(token=TOKEN) as writer, pytest.raises(WriteError) as caught:
        writer.create_page(parent=PARENT, raw_properties=PROPERTIES)
    clean(caught.value)
    assert caught.value.outcome == "unknown"
    assert len(notion.requests) == 1


@pytest.mark.parametrize("field", ["id", "page_id", "data_source_id"])
@pytest.mark.parametrize(
    "bad_id",
    [
        "not-a-uuid",
        "{" + PAGE_ID + "}",
        PAGE_ID.replace("-", "", 1),
        "urn:uuid:" + PAGE_ID,
    ],
)
def test_malformed_response_id(notion, field, bad_id):
    key = "page_id" if field == "id" else field
    result = page()
    if field == "id":
        result["id"] = bad_id
    else:
        result["parent"] = {key: bad_id}
    notion.add("POST", "/v1/pages", ok(result))
    with open_writer(token=TOKEN) as writer, pytest.raises(WriteError) as caught:
        writer.create_page(parent={key: PAGE_ID}, raw_properties={})
    clean(caught.value)
    assert (caught.value.kind, caught.value.outcome) == ("malformed", "unknown")
    assert len(notion.requests) == 1


def test_malformed_database_id_in_data_source_parent(notion):
    parent = {"data_source_id": DATA_SOURCE_ID}
    returned = {**parent, "database_id": "not-a-uuid"}
    notion.add("POST", "/v1/pages", ok({**page(), "parent": returned}))
    with open_writer(token=TOKEN) as writer, pytest.raises(WriteError) as caught:
        writer.create_page(parent=parent, raw_properties={})
    assert (caught.value.kind, caught.value.outcome) == ("malformed", "unknown")
    assert len(notion.requests) == 1


@pytest.mark.parametrize("dashless", [True, False])
def test_response_id_forms(notion, dashless):
    result = {**page(), "parent": PARENT.copy()}
    if dashless:
        result["id"] = result["id"].replace("-", "")
        result["parent"]["page_id"] = PAGE_ID.replace("-", "").upper()
    notion.add("POST", "/v1/pages", ok(result))
    with open_writer(token=TOKEN) as writer:
        assert writer.create_page(parent=PARENT, raw_properties={}) == result
    assert len(notion.requests) == 1


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_update_wire(notion, version):
    target = PAGE_ID.replace("-", "").upper()
    changes = {
        "Due": {"date": None},
        "Notes": {"rich_text": []},
        "Tags": {"multi_select": [{"name": "Z"}, {"name": "A"}]},
        "Done": {"checkbox": False},
    }
    result = {**page(), "id": PAGE_ID, "extra": True}
    notion.add("PATCH", f"/v1/pages/{target}", ok(result))
    with open_writer(token=TOKEN, notion_version=version) as writer:
        assert writer.update_page_properties(target, raw_properties=changes) == result
    with pytest.raises(WriteError) as caught:
        writer.update_page_properties(target, raw_properties=changes)
    assert (caught.value.kind, caught.value.outcome) == ("closed", "not_sent")
    (request,) = notion.requests
    assert request.method == "PATCH"
    assert str(request.url) == f"https://api.notion.com/v1/pages/{target}"
    assert request.headers["Notion-Version"] == version
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert notion.body(0) == {"properties": changes}


@pytest.mark.parametrize(
    "target,changes",
    [
        (None, PROPERTIES),
        (TOKEN, PROPERTIES),
        (PAGE_ID + "/x", PROPERTIES),
        ("{" + PAGE_ID + "}", PROPERTIES),
        (PAGE_ID, {}),
        (PAGE_ID, []),
        (PAGE_ID, {" ": {}}),
        (PAGE_ID, {1: {}}),
        (PAGE_ID, {"x": None}),
        (PAGE_ID, {"x": {"value": object()}}),
        (PAGE_ID, {"x": {"n": float("nan")}}),
        (PAGE_ID, {"x": {"text": "\ud800"}}),
        (PAGE_ID, {"x": {1: True, "1": False}}),
    ],
)
def test_update_invalid(notion, target, changes):
    with open_writer(token=TOKEN) as writer, pytest.raises(WriteError) as caught:
        writer.update_page_properties(target, raw_properties=changes)
    clean(caught.value)
    assert (caught.value.kind, caught.value.outcome) == ("invalid", "not_sent")
    assert not notion.requests


@pytest.mark.parametrize(
    "reply",
    [
        httpx.ReadTimeout(TOKEN),
        httpx.WriteError(PROVIDER_TEXT),
        httpx.Response(200, content=TOKEN),
        ok(None),
        ok({"object": "page"}),
        ok({"object": "block", "id": PAGE_ID}),
        ok({"object": "page", "id": PAGE_ID, "request_status": {"type": "incomplete"}}),
        *(
            ok({"object": "page", "id": uid})
            for uid in (
                None,
                1,
                DATA_SOURCE_ID,
                "{" + PAGE_ID + "}",
                "urn:uuid:" + PAGE_ID,
                PAGE_ID.replace("-", "", 1),
            )
        ),
    ],
)
def test_update_unknown(notion, reply):
    notion.add("PATCH", f"/v1/pages/{PAGE_ID}", reply)
    with open_writer(token=TOKEN) as writer, pytest.raises(WriteError) as caught:
        writer.update_page_properties(PAGE_ID, raw_properties=PROPERTIES)
    clean(caught.value)
    assert caught.value.outcome == "unknown"
    assert len(notion.requests) == 1


def test_update_paced_after_create(notion, clock):
    notion.add("POST", "/v1/pages", ok(page()))
    notion.add("PATCH", f"/v1/pages/{PAGE_ID}", ok({"object": "page", "id": PAGE_ID}))
    with open_writer(token=TOKEN, min_interval_seconds=1) as writer:
        writer.create_page(parent=PARENT, raw_properties={})
        writer.update_page_properties(PAGE_ID, raw_properties=PROPERTIES)
    assert clock.sleeps == [1]
    assert len(notion.requests) == 2


def fail(*args: Any, **kwargs: Any) -> Never:
    raise RuntimeError(TOKEN)


@pytest.mark.parametrize("after_send", [False, True])
def test_clock_failure(notion, monkeypatch, after_send):
    # Fail either in pacing or recording the completion of the POST.
    runtime = _reader._Runtime(
        transport=httpx.MockTransport(notion.handler), monotonic=fail
    )
    monkeypatch.setattr(_reader, "_runtime", lambda: runtime)
    notion.add("POST", "/v1/pages", ok(page()))
    with open_writer(token=TOKEN, min_interval_seconds=1) as writer:
        if not after_send:
            monkeypatch.setattr(_reader.Reader, "_pace", fail)
        with pytest.raises(WriteError) as caught:
            writer.create_page(parent=PARENT, raw_properties={})
    clean(caught.value)
    assert caught.value.outcome == ("unknown" if after_send else "not_sent")
    assert len(notion.requests) == int(after_send)


def test_setup_failure(monkeypatch):
    closed = []
    monkeypatch.setattr(httpx.Client, "close", lambda client: closed.append(client))
    monkeypatch.setattr(_reader, "Client", fail)
    with pytest.raises(WriteError) as caught:
        open_writer(token=TOKEN)
    clean(caught.value)
    assert caught.value.outcome == "not_sent"
    (client,) = closed
    assert not client.trust_env and not client.follow_redirects


@pytest.mark.parametrize("success", [True, False])
def test_close_failure(notion, monkeypatch, success):
    notion.add("POST", "/v1/pages", ok(page()) if success else httpx.ReadTimeout(TOKEN))
    monkeypatch.setattr(_reader.Client, "close", fail)
    with pytest.raises(WriteError) as caught, open_writer(token=TOKEN) as writer:
        assert writer.create_page(parent=PARENT, raw_properties={}) == page()
    clean(caught.value)
    assert caught.value.outcome == "unknown"
    assert caught.value.kind == ("cleanup" if success else "transient")
    writer.close()
    assert len(notion.requests) == 1
