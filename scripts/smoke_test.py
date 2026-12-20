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
import json  # noqa: E402
from importlib import metadata  # noqa: E402
from io import BytesIO  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest import mock  # noqa: E402

import httpx  # noqa: E402

import notion_core  # noqa: E402
from notion_core import _reader, blocks, media, values  # noqa: E402
from notion_core.writes import WriteError, Writer, open_writer  # noqa: E402

location = Path(notion_core.__file__).resolve()
assert "site-packages" in location.parts, f"imported from the source tree: {location}"
assert (location.parent / "py.typed").exists(), "py.typed missing from the wheel"
assert notion_core.__version__ == metadata.version("notion-core")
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

# The guard itself, so a broken guard cannot pass silently.
try:
    socket.create_connection(("127.0.0.1", 9))
except OSError:
    pass
assert attempts == ["blocked"], attempts

print(
    f"notion-core {notion_core.__version__} OK from {location.parent}", file=sys.stderr
)
