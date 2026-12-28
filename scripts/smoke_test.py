"""Exercise an installed copy of the package, not the source tree.

Run it from outside the repository, with the interpreter of an environment
the built wheel was installed into:

    python /path/to/scripts/smoke_test.py

A test run from the repository root can pass against the source files while
the wheel is broken or missing a module. This one fails unless the package is
imported from site-packages. It sends nothing over the network: the socket
entry points are replaced with refusals before anything else is imported,
and requests are answered by a canned transport.
"""

import socket
import sys
from typing import Any

attempts: list[str] = []


def refuse(*args: Any, **kwargs: Any) -> Any:
    attempts.append("blocked")
    raise OSError("network access is blocked in the smoke test")


socket.socket.connect = socket.socket.connect_ex = refuse  # type: ignore[method-assign]
socket.create_connection = socket.getaddrinfo = refuse

assert "notion_core" not in sys.modules, "notion_core imported before the guard"

import importlib.util  # noqa: E402
import inspect  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import tempfile  # noqa: E402
from importlib import metadata  # noqa: E402
from io import BytesIO  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest import mock  # noqa: E402

import httpx  # noqa: E402

import notion_core  # noqa: E402
from notion_core import _reader, blocks, bulk, media, pacing, values  # noqa: E402
from notion_core.writes import (  # noqa: E402
    Session,
    WriteError,
    Writer,
    open_session,
    open_writer,
)

location = Path(notion_core.__file__).resolve()
assert "site-packages" in location.parts, f"imported from the source tree: {location}"
assert (location.parent / "py.typed").exists(), "py.typed missing from the wheel"
assert notion_core.__version__ == metadata.version("notion-core") == "0.3.0"
assert sorted(bulk.__all__) == [
    "AppendChildren",
    "Batch",
    "Create",
    "CreateLinkedView",
    "CreateView",
    "Operation",
    "Report",
    "Result",
    "Update",
    "UpdateBlock",
    "UpdateSchema",
    "UpdateView",
    "prepare",
]
for name in bulk.__all__:
    exported = getattr(bulk, name)
    # Operation is the union of the item types, not a class to call.
    assert name == "Operation" or callable(exported), name
for method in (notion_core.Reader.get_page, notion_core.Reader.query_pages):
    selector = inspect.signature(method).parameters["filter_properties"]
    assert selector.kind is inspect.Parameter.KEYWORD_ONLY and selector.default is None
assert callable(Writer.update_schema)
assert callable(Writer.create_linked_view)
assert importlib.util.find_spec("django") is None, "django is installed"

DATABASE_ID = "00000000-0000-4000-8000-0000000000d1"
TOKEN = "-".join(["smoke", "token"])
seen: list[httpx.Request] = []


def answer(request: httpx.Request) -> httpx.Response:
    seen.append(request)
    body = {"object": "database", "id": DATABASE_ID}
    return httpx.Response(200, content=json.dumps(body).encode())


runtime = _reader._Runtime(transport=httpx.MockTransport(answer))
with (
    mock.patch.object(_reader, "_runtime", lambda: runtime),
    notion_core.open_reader(token=TOKEN) as reader,
):
    database = reader.get_database(DATABASE_ID)

assert database == {"object": "database", "id": DATABASE_ID}
(request,) = seen
assert str(request.url) == f"https://api.notion.com/v1/databases/{DATABASE_ID}"
assert request.headers["Notion-Version"] == "2025-09-03"

try:
    reader.get_database(DATABASE_ID)
except notion_core.ReadError as error:
    assert error.kind == "closed"
else:
    raise AssertionError("a closed reader answered")

source = {
    "object": "data_source",
    "id": "0" * 32,
    "properties": {"Due": {"id": "d", "type": "date", "date": {}}},
}
seen.clear()


def retrieve(request: httpx.Request) -> httpx.Response:
    seen.append(request)
    return httpx.Response(200, json=source)


runtime = _reader._Runtime(transport=httpx.MockTransport(retrieve))
with (
    mock.patch.object(_reader, "_runtime", lambda: runtime),
    notion_core.open_reader(token=TOKEN) as reader,
):
    schema = reader.get_schema(source["id"])

assert schema.diff(notion_core.Schema(source)) == ()
assert schema.by_id("d").name == "Due"
values.validate(schema, {"Due": None})
changes = values.encode(schema, {"Due": None})
assert changes == {"Due": {"date": None}}
assert values.decode({"Due": {"type": "date", "date": None}}) == {"Due": None}
(request,) = seen
assert request.url.path == "/v1/data_sources/" + "0" * 32
seen.clear()
parent = {"data_source_id": "0" * 32}
page = {"object": "page", "id": "1" * 32, "parent": parent}


def create(request: httpx.Request) -> httpx.Response:
    seen.append(request)
    return httpx.Response(200, json=page)


runtime = _reader._Runtime(transport=httpx.MockTransport(create))
with (
    mock.patch.object(_reader, "_runtime", lambda: runtime),
    open_writer(token=TOKEN) as writer,
):
    assert isinstance(writer, Writer)
    assert writer.create_page(parent=parent, raw_properties={}) == page
    assert writer.update_page_properties("1" * 32, raw_properties=changes) == page

try:
    writer.create_page(parent=parent, raw_properties={})
except WriteError as failure:
    assert failure.outcome == "not_sent"
else:
    raise AssertionError("a closed writer answered")
request, patch = seen
assert patch.method == "PATCH"
assert str(patch.url) == "https://api.notion.com/v1/pages/" + "1" * 32
assert json.loads(patch.content) == {"properties": changes}
assert (
    request.method == "POST" and str(request.url) == "https://api.notion.com/v1/pages"
)
assert json.loads(request.content) == {"parent": parent, "properties": {}}

seen.clear()
child = blocks.paragraph([blocks.text("Summary", bold=True)])
returned = {
    **child,
    "id": "2" * 32,
    "parent": {"type": "page_id", "page_id": page["id"]},
}
batch = {
    "object": "list",
    "results": [returned],
    "has_more": False,
    "next_cursor": None,
}
page_parent = {"page_id": "4" * 32}
created = {**page, "parent": page_parent}
anchor = "5" * 32
answers = iter([created, batch, batch, returned, {**page, "in_trash": False}, returned])


def content(request: httpx.Request) -> httpx.Response:
    seen.append(request)
    return httpx.Response(200, json=next(answers))


runtime = _reader._Runtime(transport=httpx.MockTransport(content))
with (
    mock.patch.object(_reader, "_runtime", lambda: runtime),
    open_writer(token=TOKEN) as writer,
    notion_core.open_reader(token=TOKEN) as reader,
):
    assert (
        writer.create_page(parent=page_parent, raw_properties={}, children=[child])
        == created
    )
    assert writer.append_children(page["id"], children=[child]) == batch
    assert writer.append_children(page["id"], children=[child], after=anchor) == batch
    assert (
        writer.update_block(returned["id"], raw_block={"paragraph": child["paragraph"]})
        == returned
    )
    assert writer.set_page_in_trash(page["id"], in_trash=False)["in_trash"] is False
    assert reader.get_block(returned["id"]) == returned
block_path = f"/v1/blocks/{returned['id']}"
assert [(r.method, r.url.path) for r in seen] == [
    ("POST", "/v1/pages"),
    ("PATCH", f"/v1/blocks/{page['id']}/children"),
    ("PATCH", f"/v1/blocks/{page['id']}/children"),
    ("PATCH", block_path),
    ("PATCH", f"/v1/pages/{page['id']}"),
    ("GET", block_path),
]
assert all(not r.url.query for r in seen)
assert all(r.headers["Notion-Version"] == "2025-09-03" for r in seen)
assert [json.loads(r.content) for r in seen[:-1]] == [
    {"parent": page_parent, "properties": {}, "children": [child]},
    {"children": [child]},
    {"children": [child], "after": anchor},
    {"paragraph": child["paragraph"]},
    {"in_trash": False},
]
assert not seen[-1].content

seen.clear()
answers = iter([batch])
runtime = _reader._Runtime(transport=httpx.MockTransport(content))
with (
    mock.patch.object(_reader, "_runtime", lambda: runtime),
    open_writer(token=TOKEN, notion_version="2026-12-01") as writer,
):
    assert writer.append_children(page["id"], children=[child], after=anchor) == batch
(request,) = seen
assert request.method == "PATCH"
assert str(request.url) == f"https://api.notion.com/v1/blocks/{page['id']}/children"
assert request.headers["Notion-Version"] == "2026-12-01"
assert json.loads(request.content) == {
    "children": [child],
    "position": {"type": "after_block", "after_block": {"id": anchor}},
}

seen.clear()
root = page | {"properties": {}, "last_edited_time": "2026-01-01T00:00:00Z"}
toggle = {
    "object": "block",
    "id": "2" * 32,
    "parent": {"type": "page_id", "page_id": page["id"]},
    "type": "toggle",
    "toggle": {"rich_text": []},
    "has_children": True,
}
leaf = {
    "object": "block",
    "id": "3" * 32,
    "parent": {"type": "block_id", "block_id": toggle["id"]},
    "type": "paragraph",
    "paragraph": {"rich_text": [{"plain_text": "Nested"}]},
    "has_children": False,
}
envelope = {"object": "list", "has_more": False, "next_cursor": None}
paths = {
    f"/v1/pages/{page['id']}": root,
    f"/v1/blocks/{page['id']}/children": envelope | {"results": [toggle]},
    f"/v1/blocks/{toggle['id']}/children": envelope | {"results": [leaf]},
}


def document_answer(request: httpx.Request) -> httpx.Response:
    seen.append(request)
    return httpx.Response(200, json=paths[request.url.path])


runtime = _reader._Runtime(transport=httpx.MockTransport(document_answer))
with (
    mock.patch.object(_reader, "_runtime", lambda: runtime),
    notion_core.open_reader(token=TOKEN) as reader,
):
    document = reader.get_document(page["id"])

assert isinstance(document, notion_core.Document) and document.is_complete
assert document.blocks[0].children[0] is document.by_id(leaf["id"])
assert document.plain_text().endswith("Nested")
assert [r.url.path for r in seen] == [*paths, next(iter(paths))]
assert all(r.method == "GET" for r in seen)

seen.clear()
upload_id = "8" * 32
upload_path = f"/v1/file_uploads/{upload_id}"
upload_state = {"object": "file_upload", "id": upload_id, "status": "uploaded"}


def upload_answer(request: httpx.Request) -> httpx.Response:
    seen.append(request)
    state = upload_state if len(seen) > 1 else dict(upload_state, status="pending")
    return httpx.Response(200, json=state)


runtime = _reader._Runtime(transport=httpx.MockTransport(upload_answer))
source_bytes = BytesIO(b"fixture")
with (
    mock.patch.object(_reader, "_runtime", lambda: runtime),
    open_writer(token=TOKEN) as writer,
    notion_core.open_reader(token=TOKEN) as reader,
):
    upload = writer.upload_file(
        source_bytes, filename="a.png", content_type="image/png"
    )
    assert reader.get_file_upload(upload.id) == upload_state
assert not source_bytes.closed and isinstance(upload, media.UploadReference)
assert media.image_block(upload)["image"] == media.page_cover(upload)
assert media.files_entry(upload)["file_upload"]["id"] == upload_id
assert media.file_block(upload)["file"] == media.files_entry(upload)
assert [(r.method, r.url.path) for r in seen] == [
    ("POST", "/v1/file_uploads"),
    ("POST", upload_path + "/send"),
    ("GET", upload_path),
]
assert b"fixture" in seen[1].content

# Rehearse a dependency and a lost response. The journal belongs to the
# caller; the library never infers the next step from a receipt.
root_id, first_id, second_id, second_db, table_id, template_id = (
    digit * 32 for digit in "234567"
)
page_scope = {"type": "page_id", "page_id": root_id}
first = {
    "object": "database",
    "id": DATABASE_ID,
    "parent": page_scope,
    "data_sources": [{"id": first_id, "name": "Projects"}],
}
second = {
    "object": "database",
    "id": second_db,
    "parent": page_scope,
    "data_sources": [{"id": second_id, "name": "Tasks"}],
}
first_scope = {"type": "database_id", "database_id": DATABASE_ID}
second_scope = {"type": "database_id", "database_id": second_db}
name_field = {"id": "title", "type": "title", "title": {}}
forward = {"data_source_id": first_id, "type": "single_property", "single_property": {}}
projects = {
    "object": "data_source",
    "id": first_id,
    "parent": first_scope,
    "properties": {"Name": name_field},
}
tasks = {
    "object": "data_source",
    "id": second_id,
    "parent": second_scope,
    "properties": {
        "Name": name_field,
        "Project": {"id": "r%3A", "type": "relation", "relation": forward},
    },
}
table_ref = {"object": "view", "id": table_id}
table = table_ref | {
    "name": "All",
    "type": "table",
    "parent": first_scope,
    "data_source_id": first_id,
}
choice = {"id": template_id, "name": "Brief", "is_default": False}
blank = {
    "object": "page",
    "id": "8" * 32,
    "parent": {"data_source_id": first_id},
    "properties": {},
}
replies = [
    ("POST", "/v1/databases", first),
    ("GET", f"/v1/databases/{DATABASE_ID}", first),
    ("GET", f"/v1/data_sources/{first_id}", projects),
    (
        "GET",
        f"/v1/data_sources/{first_id}/templates",
        {"templates": [choice], "has_more": False, "next_cursor": None},
    ),
    (
        "GET",
        "/v1/views",
        envelope | {"type": "view", "view": {}, "results": [table_ref]},
    ),
    ("GET", f"/v1/views/{table_id}", table),
    ("PATCH", f"/v1/views/{table_id}", table | {"name": "Index"}),
    ("POST", "/v1/pages", blank),
    ("GET", f"/v1/pages/{blank['id']}", blank),
    ("POST", "/v1/databases", second),
    ("GET", f"/v1/databases/{second_db}", second),
    ("GET", f"/v1/data_sources/{second_id}", tasks),
    ("POST", "/v1/views", None),
]
seen.clear()


def provision_answer(request: httpx.Request) -> httpx.Response:
    seen.append(request)
    _, _, reply = replies[len(seen) - 1]
    if reply is None:
        raise httpx.ReadTimeout("lost receipt")
    return httpx.Response(200, json=reply)


def inspect_source(
    r: notion_core.Reader, receipt: dict[str, Any]
) -> notion_core.Schema:
    container = r.get_database(receipt["id"])
    assert container["id"] == receipt["id"] and container["parent"] == page_scope
    (initial,) = receipt["data_sources"]
    (match,) = [s for s in container["data_sources"] if s["id"] == initial["id"]]
    snapshot = r.get_schema(match["id"])
    assert snapshot.raw["parent"] == {
        "type": "database_id",
        "database_id": container["id"],
    }
    assert snapshot.by_id("title").type == "title"
    return snapshot


def rehearse(r: notion_core.Reader, w: Writer) -> dict[str, Any]:
    receipts = []
    base = {"Name": {"title": {}}}
    container = w.create_database(
        parent_page_id=root_id,
        title="Projects",
        initial_data_source={"properties": base},
    )
    receipts.append(container)
    project = inspect_source(r, container)
    templates = list(r.iter_templates(project.source_id))
    (selected,) = [t for t in templates if t["id"] == template_id]
    (ref,) = list(r.iter_views(container["id"]))
    existing = r.get_view(ref["id"])
    assert existing["parent"] == first_scope and existing["type"] == "table"
    assert existing["data_source_id"] == project.source_id
    receipts.append(w.update_view(existing["id"], raw_changes={"name": "Index"}))
    accepted = w.create_page(
        parent={"data_source_id": project.source_id},
        raw_properties={},
        template_id=selected["id"],
    )
    receipts.append(accepted)
    observed = r.get_page(accepted["id"])
    assert observed["id"] == accepted["id"] and observed["properties"] == {}
    link = {
        "data_source_id": project.source_id,
        "type": "single_property",
        "single_property": {},
    }
    dependent = w.create_database(
        parent_page_id=root_id,
        title="Tasks",
        initial_data_source={"properties": base | {"Project": {"relation": link}}},
    )
    receipts.append(dependent)
    task = inspect_source(r, dependent)
    relation = task.by_name("Project")
    assert relation.type == "relation" and relation.config == link
    assert task.by_id(relation.id).name == "Project"
    intent = {
        "name": "Links",
        "type": "table",
        "configuration": {
            "type": "table",
            "properties": [{"property_id": relation.id, "visible": True}],
        },
    }
    try:
        w.create_view(
            database_id=dependent["id"], data_source_id=task.source_id, raw_view=intent
        )
    except WriteError as exc:
        assert exc.outcome == "unknown" and exc.kind == "transient"
        return {
            "receipts": receipts,
            "initial_view": existing,
            "templates": templates,
            "template_application": "unverified",
            "relation": relation.raw,
            "interrupted": {
                "operation": "create_view",
                "outcome": exc.outcome,
                "source": task.source_id,
                "intent": intent,
            },
        }
    raise AssertionError("expected an uncertain creation")


runtime = _reader._Runtime(transport=httpx.MockTransport(provision_answer))
with (
    mock.patch.object(_reader, "_runtime", lambda: runtime),
    open_writer(token=TOKEN) as writer,
    notion_core.open_reader(token=TOKEN) as reader,
):
    journal = rehearse(reader, writer)
assert journal["interrupted"]["outcome"] == "unknown"
assert journal["receipts"] == [first, table | {"name": "Index"}, blank, second]
assert journal["relation"]["id"] == "r%3A"
assert [(r.method, r.url.path) for r in seen] == [(m, p) for m, p, _ in replies]
assert dict(seen[4].url.params) == {"database_id": DATABASE_ID}
assert json.loads(seen[6].content) == {"name": "Index"}
assert json.loads(seen[9].content)["initial_data_source"]["properties"]["Project"] == {
    "relation": forward
}
assert json.loads(seen[-1].content) == journal["interrupted"]["intent"] | {
    "database_id": second_db,
    "data_source_id": second_id,
}

# One session for reads and writes, with events, a budget and shared pacing
# in a private temporary directory.
seen.clear()
answers = iter([created, created])
events: list[notion_core.RequestEvent] = []
runtime = _reader._Runtime(transport=httpx.MockTransport(content))
with tempfile.TemporaryDirectory() as private:
    os.chmod(private, 0o700)
    pacer = pacing.SharedPacer(private, alias="smoke", interval_seconds=0.001)
    with (
        mock.patch.object(_reader, "_runtime", lambda: runtime),
        open_session(
            token=TOKEN, on_request=events.append, request_budget=2, shared_pacer=pacer
        ) as session,
    ):
        assert isinstance(session, Session)
        assert session.writer.create_page(parent=page_parent, raw_properties={})
        assert session.reader.get_page(created["id"]) == created
        try:
            session.reader.get_page(created["id"])
        except notion_core.ReadError as error:
            assert error.kind == "fatal"
        else:
            raise AssertionError("the budget was not applied")
        counters = session.counters
    assert (Path(private) / pacing.FILENAME).is_file()
assert isinstance(counters, notion_core.RequestCounters)
assert (counters.attempts, counters.succeeded, counters.refused) == (2, 2, 1)
assert [(e.endpoint, e.method, e.status) for e in events] == [
    ("pages.create", "POST", 200),
    ("pages.retrieve", "GET", 200),
]
assert len(seen) == 2

# The guard itself, so a broken guard cannot pass silently.
try:
    socket.create_connection(("127.0.0.1", 9))
except OSError:
    pass
assert attempts == ["blocked"], attempts

print(
    f"notion-core {notion_core.__version__} OK from {location.parent}", file=sys.stderr
)
