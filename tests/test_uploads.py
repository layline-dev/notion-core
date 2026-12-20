"""Upload requests through the SDK and guarded mock transport."""

import traceback
from dataclasses import replace
from io import BytesIO, StringIO
from typing import TypedDict

import httpx
import pytest

from notion_core import ReadError
from notion_core.writes import WriteError, open_writer
from tests.fake_notion import BLOCK_ID, PAGE_ID, TOKEN, error, ok

pytestmark = pytest.mark.usefixtures("make_reader")
ROOT = "/v1/file_uploads"
ITEM = f"{ROOT}/{BLOCK_ID}"
SEND = ITEM + "/send"
END = ITEM + "/complete"


class Metadata(TypedDict):
    filename: str
    content_type: str


META: Metadata = {"filename": "private.png", "content_type": "image/png"}
PENDING = {"object": "file_upload", "id": BLOCK_ID, "status": "pending"}
DONE = {**PENDING, "status": "uploaded", "expiry_time": None}
SECRET = f"{TOKEN} private.png https://example.invalid/?signature=private binary-data"


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_single(notion, clock, make_reader, version):
    notion.add("POST", ROOT, ok(PENDING))
    notion.add("POST", SEND, ok(dict(DONE, content_length=3)))
    notion.add("GET", ITEM, ok(DONE))
    source = BytesIO(b"skipabc")
    source.seek(4)
    with open_writer(token=TOKEN, notion_version=version, min_interval_seconds=1) as w:
        ref = w.upload_file(source, **META)
    assert not source.closed and source.tell() == 7
    assert ref.id == BLOCK_ID and ref.expiry_time is None
    assert make_reader(notion_version=version).get_file_upload(ref.id) == DONE
    assert clock.sleeps == [1]
    assert notion.body(0) == {**META, "mode": "single_part"}
    form = notion.requests[1].content
    assert b'filename="private.png"\r\nContent-Type: image/png\r\n\r\nabc\r\n' in form
    assert b"part_number" not in form
    assert all(r.headers["Notion-Version"] == version for r in notion.requests)


@pytest.mark.parametrize(
    "stream,size",
    [
        (BytesIO(), None),
        (StringIO("foo"), None),
        ("/path", 1),
        ("https://example.invalid", None),
        (BytesIO(b"x"), True),
        (BytesIO(b"x"), 0),
        (BytesIO(b"x"), 2),
        (BytesIO(b"xx"), 1),
        (BytesIO(b"x"), 5 * 1024**3 + 1),
        (object(), None),
    ],
)
def test_invalid(notion, stream, size):
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.upload_file(stream, size=size, **META)
    assert (exc.value.kind, exc.value.outcome) == ("invalid", "not_sent")
    assert not notion.requests


@pytest.mark.parametrize(
    "extra",
    [{"filename": x} for x in ("", "../x", 'a"b', "a\nb", "é" * 451)]
    + [{"content_type": x} for x in ("a", "image/png\r\nx: y", "text/*", "image/🥚")],
)
def test_bad_headers(notion, extra):
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.upload_file(BytesIO(b"x"), **(META | extra))
    assert exc.value.outcome == "not_sent" and not notion.requests


@pytest.mark.parametrize(
    "change",
    [
        {"id": PAGE_ID},
        {"status": "other"},
        {"expiry_time": "bad"},
        {"content_length": True},
        {"object": "page"},
        {"has_more": True},
        {"number_of_parts": {"total": 3, "sent": 1}},
    ],
)
@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_bad_read(make_reader, notion, change, version):
    notion.add("GET", ITEM, ok(DONE | change))
    with pytest.raises(ReadError) as exc:
        make_reader(notion_version=version).get_file_upload(BLOCK_ID)
    assert exc.value.kind == "malformed"


@pytest.mark.parametrize(
    "status,total,sent",
    [
        ("failed", 3, 1),
        ("expired", 3, 1),
        ("pending", 3, 3),
        ("uploaded", 0, 0),
        ("uploaded", 1, 1),
    ],
)
def test_inspect_progress(make_reader, notion, status, total, sent):
    state = dict(PENDING, status=status, number_of_parts={"total": total, "sent": sent})
    notion.add("GET", ITEM, ok(state))
    assert make_reader().get_file_upload(BLOCK_ID) == state


@pytest.mark.parametrize(
    "change,expected",
    [
        ({"expiry_time": "bad"}, BLOCK_ID),
        ({"content_length": True}, BLOCK_ID),
        ({"object": "page"}, None),
        ({"id": TOKEN}, None),
        ({"id": "invalid"}, None),
    ],
)
def test_malformed_create_identity(notion, change, expected):
    notion.add("POST", ROOT, ok(PENDING | change))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.upload_file(BytesIO(b"x"), **META)
    e = exc.value
    assert (e.stage, e.kind, e.outcome) == ("create", "malformed", "unknown")
    assert e.upload_id == expected
    assert len(notion.requests) == 1


def test_create_id_containing_token_is_not_retained(notion):
    notion.add("POST", ROOT, ok(PENDING))
    with open_writer(token=BLOCK_ID[-12:]) as w, pytest.raises(WriteError) as exc:
        w.upload_file(BytesIO(b"x"), **META)
    assert exc.value.stage == "create" and exc.value.upload_id is None
    assert len(notion.requests) == 1


def test_overlong_read(notion):
    class Overlong:
        def read(self, n):
            return bytes(n + 1)

    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.upload_file(Overlong(), size=2, **META)
    assert (exc.value.stage, exc.value.outcome) == ("read", "not_sent")
    assert not notion.requests


@pytest.mark.parametrize("size,consumed", [(20, 20), (21, 10)])
@pytest.mark.parametrize("malformed", [False, True])
def test_failed_create_releases_preflight(notion, scaled, size, consumed, malformed):
    notion.add("POST", ROOT, ok(DONE) if malformed else httpx.ReadTimeout(SECRET))
    source = BytesIO(bytes(range(size)))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.upload_file(source, size=size, **META)
    failure = exc.value
    assert (failure.stage, failure.outcome) == ("create", "unknown")
    assert failure.part_number is None
    assert failure.upload_id == (BLOCK_ID if malformed else None)
    assert len(notion.requests) == 1
    assert not source.closed and source.tell() == consumed
    # The caller owns the stream; the traceback must not also own a chunk copy.
    for frame, _ in traceback.walk_tb(failure.__traceback__):
        if frame.f_globals.get("__name__") == "notion_core._uploads":
            assert bytes(range(consumed)) not in frame.f_locals.values()


@pytest.mark.parametrize("fail", [False, True])
def test_release_sdk_parts(notion, scaled, monkeypatch, fail):
    # Retain SDK arguments like an HTTP request cycle, not a memory benchmark.
    notion.add("POST", ROOT, ok(PENDING))
    notion.add(
        "POST", SEND, ok(PENDING), httpx.ReadTimeout(SECRET) if fail else ok(PENDING)
    )
    if not fail:
        notion.add("POST", SEND, ok(PENDING))
        notion.add("POST", END, ok(DONE))
    source = BytesIO(bytes(21))
    parts = []
    with open_writer(token=TOKEN) as w:
        api = w._session._sdk.file_uploads
        send = api.send

        def capture(uid, **kwargs):
            assert all(getattr(part, "closed", True) for part in parts)
            parts.append(kwargs["file"][1])
            return send(uid, **kwargs)

        monkeypatch.setattr(api, "send", capture)
        if fail:
            with pytest.raises(WriteError) as exc:
                w.upload_file(source, **META)
            assert exc.value.part_number == 2
        else:
            w.upload_file(source, **META)
        assert not source.closed
        assert len(parts) == (2 if fail else 3)
        assert all(isinstance(part, BytesIO) and part.closed for part in parts)


class Short:
    def __init__(self, data):
        self.source = BytesIO(data)

    def read(self, n):
        assert 0 < n <= 20
        return self.source.read(min(n, 3))


@pytest.fixture
def scaled(monkeypatch):
    monkeypatch.setattr("notion_core._uploads._SINGLE", 20)
    monkeypatch.setattr("notion_core._uploads._PART", 10)


@pytest.mark.parametrize("total", [0, 1])
def test_single_progress(notion, total):
    for path, item, sent in [(ROOT, PENDING, 0), (SEND, DONE, total)]:
        progress = {"total": total, "sent": sent}
        notion.add("POST", path, ok(dict(item, number_of_parts=progress)))
    with open_writer(token=TOKEN) as w:
        assert w.upload_file(BytesIO(b"x"), **META).id == BLOCK_ID


@pytest.mark.parametrize(
    "change",
    [
        {"in_trash": True},
        {"number_of_parts": {"total": 1, "sent": 0}},
        {"number_of_parts": {"total": 2, "sent": 1}},
    ],
)
def test_bad_single_progress(notion, change):
    notion.add("POST", ROOT, ok(PENDING))
    notion.add("POST", SEND, ok(DONE | change))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.upload_file(BytesIO(b"x"), **META)
    assert (exc.value.kind, exc.value.outcome) == ("malformed", "unknown")
    assert exc.value.upload_id == BLOCK_ID and exc.value.part_number is None
    assert len(notion.requests) == 2


BAD_PROGRESS = [
    {"in_trash": 0},
    {"in_trash": None},
    {"number_of_parts": None},
    {"number_of_parts": 3},
    {"number_of_parts": {"sent": 1}},
    {"number_of_parts": {"total": 3}},
    {"number_of_parts": {"total": True, "sent": 1}},
    {"number_of_parts": {"total": 3, "sent": True}},
    {"number_of_parts": {"total": 3.0, "sent": 1}},
    {"number_of_parts": {"total": 3, "sent": SECRET}},
    {"number_of_parts": {"total": -1, "sent": 0}},
    {"number_of_parts": {"total": 3, "sent": -1}},
    {"number_of_parts": {"total": 3, "sent": 4}},
]


@pytest.mark.parametrize("change", BAD_PROGRESS)
def test_bad_progress_read(make_reader, notion, change):
    notion.add("GET", ITEM, ok(PENDING | change))
    with pytest.raises(ReadError) as exc:
        make_reader().get_file_upload(BLOCK_ID)
    assert exc.value.kind == "malformed"


def test_trashed_progress_read(make_reader, notion):
    state = dict(PENDING, in_trash=True, number_of_parts={"total": 3, "sent": 1})
    notion.add("GET", ITEM, ok(state))
    assert make_reader().get_file_upload(BLOCK_ID) == state


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
@pytest.mark.parametrize(
    "step,change",
    [
        (None, {}),
        (0, {"number_of_parts": {"total": 2, "sent": 0}}),
        (0, {"number_of_parts": {"total": 3, "sent": 1}}),
        (1, {"number_of_parts": {"total": 3, "sent": 2}}),
        (2, {"number_of_parts": {"total": 3, "sent": 0}}),
        (3, {"number_of_parts": {"total": 4, "sent": 3}}),
        (4, {"number_of_parts": {"total": 3, "sent": 0}}),
        (4, {"number_of_parts": {"total": 4, "sent": 3}}),
    ]
    + [(i, {"in_trash": True}) for i in range(5)]
    + [(1, change) for change in BAD_PROGRESS],
)
def test_receipt_progress(notion, scaled, version, step, change):
    for i, path in enumerate((ROOT, SEND, SEND, SEND, END)):
        item = dict(
            DONE if path == END else PENDING,
            number_of_parts={"total": 3, "sent": min(i, 3)},
            in_trash=False,
        )
        notion.add("POST", path, ok(item | change if i == step else item))
    with open_writer(token=TOKEN, notion_version=version) as w:
        if step is None:
            assert w.upload_file(BytesIO(bytes(21)), **META).id == BLOCK_ID
            assert len(notion.requests) == 5
            return
        with pytest.raises(WriteError) as exc:
            w.upload_file(BytesIO(bytes(21)), **META)
    e = exc.value
    assert (e.kind, e.outcome) == ("malformed", "unknown")
    assert e.stage == ("create", "send", "send", "send", "complete")[step]
    assert e.upload_id == BLOCK_ID and e.part_number == (None, 1, 2, 3, None)[step]
    assert len(notion.requests) == step + 1
    assert e.__context__ is None
    assert not any(word in str(e) + repr(e) for word in SECRET.split())


@pytest.mark.parametrize("size", [21, 31])
def test_wrong_declared_size(notion, scaled, size):
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.upload_file(BytesIO(b"x" * 25), size=size, **META)
    assert exc.value.outcome == "not_sent" and not notion.requests


@pytest.mark.parametrize("data", [b"x" * 20, b"x" * 22])
def test_unseekable_wrong_size(notion, scaled, data):
    notion.add("POST", ROOT, ok(PENDING))
    notion.add("POST", SEND, ok(PENDING), ok(PENDING))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.upload_file(Short(data), size=21, **META)
    assert exc.value.stage == "read" and exc.value.part_number == 3
    assert exc.value.upload_id == BLOCK_ID and len(notion.requests) == 3


def test_no_probe_of_unseekable(notion):
    stream = Short(b"abc")
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.upload_file(stream, **META)
    assert exc.value.outcome == "not_sent" and not notion.requests
    assert stream.source.tell() == 0


def test_expiring(notion, clock):
    expiry = "2026-01-02T03:04:06.000Z"
    notion.add("POST", ROOT, ok(dict(PENDING, expiry_time=expiry)))
    notion.add("POST", SEND, ok(dict(DONE, expiry_time=expiry)))
    with open_writer(token=TOKEN) as w:
        ref = w.upload_file(BytesIO(b"x"), **META)
    assert not ref.is_expired(at=clock.wall)
    assert ref.is_expired(at=clock.wall.replace(second=6))


@pytest.mark.parametrize(
    "change",
    [
        {"id": PAGE_ID},
        {"status": "pending"},
        {"content_length": 2},
        {"expiry_time": "2025-01-01T00:00:00Z"},
    ],
)
def test_no_attachment(notion, change):
    notion.add("POST", ROOT, ok(PENDING))
    notion.add("POST", SEND, ok(DONE | change))
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.upload_file(BytesIO(b"x"), **META)
    assert exc.value.outcome == "unknown" and exc.value.stage == "send"
    assert len(notion.requests) == 2


@pytest.mark.parametrize(
    "size,first_read",
    [
        (20 * 1024**2, 20 * 1024**2),
        (20 * 1024**2 + 1, 10 * 1024**2),
        (5 * 1024**3, 10 * 1024**2),
        (5 * 1024**3 + 1, None),
    ],
)
def test_real_limits_without_allocating_payload(notion, size, first_read):
    reads = []

    class Probe:
        def read(self, n):
            reads.append(n)
            return b""

    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.upload_file(Probe(), size=size, **META)
    assert reads == ([] if first_read is None else [first_read])
    assert exc.value.outcome == "not_sent" and not notion.requests


def test_deadline_during_pacing(notion, clock, monkeypatch):
    notion.add("POST", ROOT, ok(dict(PENDING, expiry_time="2026-01-02T03:04:06Z")))

    def advance(seconds):
        clock.wall = clock.wall.replace(second=6)

    with open_writer(token=TOKEN, min_interval_seconds=1) as w:
        runtime = replace(w._session._runtime, sleep=advance)
        monkeypatch.setattr(w._session, "_runtime", runtime)
        with pytest.raises(WriteError) as exc:
            w.upload_file(BytesIO(b"x"), **META)
    assert exc.value.stage == "send" and exc.value.upload_id == BLOCK_ID
    assert exc.value.outcome == "not_sent" and len(notion.requests) == 1


@pytest.mark.parametrize("length", [20, 21, 30])
@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
def test_parts(notion, scaled, length, version):
    data = bytes(range(length))
    notion.add("POST", ROOT, ok(PENDING))
    if length > 20:
        notion.add(
            "POST",
            SEND,
            ok(dict(PENDING, content_length=10)),
            ok(dict(PENDING, content_length=None)),
            ok(PENDING),
        )
        notion.add("POST", END, ok(dict(DONE, content_length=length)))
    else:
        notion.add("POST", SEND, ok(DONE))
    with open_writer(token=TOKEN, notion_version=version) as w:
        assert w.upload_file(Short(data), size=length, **META).id == BLOCK_ID
    assert all(r.headers["Notion-Version"] == version for r in notion.requests)
    if length == 20:
        assert notion.body(0) == dict(META, mode="single_part")
        assert data in notion.requests[1].content
    else:
        assert notion.body(0) == dict(META, mode="multi_part", number_of_parts=3)
        for i, request in enumerate(notion.requests[1:4]):
            assert f'name="part_number"\r\n\r\n{i + 1}\r\n'.encode() in request.content
            assert b"\r\n\r\n" + data[i * 10 : i * 10 + 10] + b"\r\n" in request.content
        assert len(notion.requests) == 5


@pytest.mark.parametrize(
    "stage,reply,outcome",
    [
        ("create", ok(DONE), "unknown"),
        ("create", ok(dict(PENDING, expiry_time="2020-01-01T00:00:00Z")), "unknown"),
        ("send", ok(dict(PENDING, id=PAGE_ID)), "unknown"),
        ("send", ok(DONE), "unknown"),
        ("send", ok(dict(PENDING, status="failed")), "unknown"),
        ("send", ok(dict(PENDING, content_length=9)), "unknown"),
        ("send", ok(dict(PENDING, part_number=2)), "unknown"),
        ("send", error(429), "rejected"),
        ("send", httpx.ReadTimeout(SECRET), "unknown"),
        (
            "send",
            httpx.Response(307, headers={"location": "https://example.invalid"}),
            "unknown",
        ),
        ("complete", ok(dict(DONE, status="expired")), "unknown"),
        ("complete", error(503), "unknown"),
        ("complete", ok(dict(DONE, content_length=20)), "unknown"),
        ("complete", ok(dict(DONE, id=PAGE_ID)), "unknown"),
        ("complete", ok(dict(DONE, expiry_time="2025-01-01T00:00:00Z")), "unknown"),
    ],
)
def test_stop(scaled, notion, stage, reply, outcome):
    notion.add("POST", ROOT, reply if stage == "create" else ok(PENDING))
    if stage == "send":
        notion.add("POST", SEND, reply)
    if stage == "complete":
        notion.add("POST", SEND, *(ok(PENDING) for _ in range(3)))
        notion.add("POST", END, reply)
    with open_writer(token=TOKEN) as w, pytest.raises(WriteError) as exc:
        w.upload_file(BytesIO(b"binary-data" * 2), **META)
    e = exc.value
    assert (e.stage, e.outcome) == (stage, outcome)
    if stage != "create":
        assert e.upload_id == BLOCK_ID
    if stage == "send":
        assert e.part_number == 1
    assert len(notion.requests) == {"create": 1, "send": 2, "complete": 5}[stage]
    assert e.__context__ is None
    assert not any(
        word in str(e) + repr(e) + "".join(traceback.format_exception_only(e))
        for word in SECRET.split()
    )
