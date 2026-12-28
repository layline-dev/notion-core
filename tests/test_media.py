from datetime import UTC, datetime, timedelta, tzinfo

import pytest

from notion_core import ReadError, _upload_receipts, media
from tests.fake_notion import BLOCK_ID, PAGE_ID, ok


@pytest.mark.parametrize(
    "address",
    [
        "example.invalid:bad",
        "example.invalid:65536",
        "example.invalid:",
        "user:pass@example.invalid",
        "@example.invalid",
        "example.invalid/a b",
        "example.invalid/\tpath",
        "example.invalid/?sig=\x00",
        "example.invalid/\x7f",
    ],
)
def test_invalid_hosted_address(address):
    hosted = {"type": "file", "file": {"url": f"https://{address}"}}
    with pytest.raises(ValueError):
        _upload_receipts.attachment(hosted, BLOCK_ID)


def test_signed_url_not_passed_to_cached_parser(monkeypatch):
    parsed = []
    split = _upload_receipts.urlsplit

    def capture(value):
        parsed.append(value)
        return split(value)

    monkeypatch.setattr(_upload_receipts, "urlsplit", capture)
    url = "https://[::1]:443/private?sig=synthetic#fragment"
    _upload_receipts.attachment({"type": "file", "file": {"url": url}}, BLOCK_ID)
    assert all("private" not in value and "sig=" not in value for value in parsed)


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
@pytest.mark.parametrize("hosted", [False, True])
def test_targeted_rereads_preserve_replacement_identity(
    make_reader, notion, version, hosted
):
    # Same owner, position and name, different asset. No URL is fetched.
    ids = ["1" * 32, "2" * 32]
    entries = []
    for uid in ids:
        payload = (
            {"type": "file", "file": {"url": f"https://example.invalid/{uid}?sig=x"}}
            if hosted
            else media.page_cover(media.UploadReference(uid))
        )
        entry = {"name": "photo.png", **payload}
        entries.append(entry)
        notion.add(
            "GET",
            f"/v1/blocks/{BLOCK_ID}",
            ok({"object": "block", "id": BLOCK_ID, "type": "image", "image": entry}),
        )
        notion.add(
            "GET",
            f"/v1/pages/{PAGE_ID}/properties/abc",
            ok(
                {
                    "object": "property_item",
                    "id": "abc",
                    "type": "files",
                    "files": [entry],
                }
            ),
        )
    reader = make_reader(notion_version=version)
    for entry in entries:
        block = reader.get_block(BLOCK_ID)
        (prop,) = reader.iter_property_items(PAGE_ID, "abc")
        assert block["id"] == BLOCK_ID and prop["id"] == "abc"
        assert block["image"] == prop["files"][0] == entry
    assert len(notion.requests) == 4


@pytest.mark.parametrize("version", ["2025-09-03", "2026-12-01"])
@pytest.mark.parametrize(
    "marker", ["has_more", "next_cursor", "next_url", "incomplete_reason"]
)
def test_nonterminal_files(make_reader, notion, marker, version):
    item = {"object": "property_item", "id": "abc", "type": "files", "files": []}
    item[marker] = True if marker == "has_more" else "unfinished"
    notion.add("GET", f"/v1/pages/{PAGE_ID}/properties/abc", ok(item))
    reader = make_reader(notion_version=version)
    with pytest.raises(ReadError) as exc:
        next(reader.iter_property_items(PAGE_ID, "abc"))
    assert exc.value.kind == "malformed"
    assert len(notion.requests) == 1


@pytest.mark.parametrize("fold", [0, 1])
def test_repeated_hour(fold):
    class RepeatedHour(tzinfo):
        def dst(self, dt):
            return timedelta(hours=1 - dt.fold)

        def utcoffset(self, dt):
            return timedelta(hours=-5) + self.dst(dt)

        def tzname(self, dt):
            return "RepeatedHour"

    deadline = datetime(2026, 11, 1, 1, 30, tzinfo=RepeatedHour(), fold=fold)
    at = deadline.replace(minute=45 if fold else 15, fold=1 - fold)
    assert media.UploadReference(BLOCK_ID, deadline).is_expired(at=at) is (fold == 0)


def test_placements(notion):
    ref = media.UploadReference(BLOCK_ID)
    data = {"type": "file_upload", "file_upload": {"id": BLOCK_ID}}
    assert media.page_cover(ref) == media.files_entry(ref) == data
    assert media.files_entry(ref, name="photo") == dict(data, name="photo")
    for kind, build in [("image", media.image_block), ("file", media.file_block)]:
        block = build(ref, caption="photo")
        assert block == {
            "object": "block",
            "type": kind,
            kind: dict(data, caption=[{"type": "text", "text": {"content": "photo"}}]),
        }
        block[kind]["file_upload"]["id"] = PAGE_ID
        assert build(ref)[kind] == data
        with pytest.raises(ValueError):
            build(ref, caption="🐶" * 1001)
        with pytest.raises(ValueError):
            build({"status": "pending", "id": BLOCK_ID})
    assert not notion.requests


def test_expiry():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    ref = media.UploadReference(BLOCK_ID, now)
    assert ref.is_expired(at=now)
    assert not ref.is_expired(at=now.replace(year=2025))
    assert not media.UploadReference(BLOCK_ID).is_expired(at=now)
    with pytest.raises(ValueError):
        media.UploadReference(BLOCK_ID, now.replace(tzinfo=None))
    with pytest.raises(ValueError):
        media.UploadReference("invalid")
    with pytest.raises(ValueError):
        media.files_entry(ref, name=" ")
