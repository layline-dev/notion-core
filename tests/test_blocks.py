import importlib

import pytest


@pytest.fixture
def blocks():
    return importlib.import_module("notion_core.blocks")


class UnhashableColor(str):
    __hash__ = None

    def __str__(self):
        return "red"


def test_valid_color_subclass(blocks):
    span = blocks.text("x", color=UnhashableColor("blue"))
    color = span["annotations"]["color"]
    assert type(color) is str and color == "blue"


def test_unknown_color_subclass(blocks):
    with pytest.raises(ValueError):
        blocks.text("x", color=UnhashableColor("unknown"))


class MisleadingText(str):
    def __str__(self):
        return "short"

    def __len__(self):
        return 1

    def encode(self, *args, **kwargs):
        return b"x"

    def strip(self, chars=None):
        return "not blank"


def test_color_bounded_before_copy(blocks, monkeypatch):
    payloads = importlib.import_module("notion_core._write_payloads")
    bounded = payloads._bounded_string
    large = MisleadingText("x" * 4096)
    checked = []

    def observe(value, limit):
        if value is large:
            checked.append(limit)
        return bounded(value, limit)

    monkeypatch.setattr(payloads, "_bounded_string", observe)
    with pytest.raises(ValueError):
        blocks.text("x", color=large)
    assert checked == [len("purple_background")]
    span = blocks.text("x", color=MisleadingText("purple_background"))
    assert span["annotations"]["color"] == "purple_background"


@pytest.mark.parametrize("field", ["content", "link"])
@pytest.mark.parametrize("value", ["x" * 2001, "😀" * 1001], ids=["length", "units"])
def test_text_limits_ignore_overrides(blocks, field, value):
    kwargs = {"content": "ok", field: MisleadingText(value)}
    with pytest.raises(ValueError):
        blocks.text(**kwargs)


def test_plain_text_and_link(blocks):
    data = blocks.text(MisleadingText("abc"), link=MisleadingText("url"))["text"]
    assert type(data["content"]) is str and data["content"] == "abc"
    assert type(data["link"]["url"]) is str and data["link"]["url"] == "url"
    with pytest.raises(ValueError):
        blocks.text("ok", link=MisleadingText("  "))


def test_detached_style_and_link_limits(blocks):
    link = "https://example.org/x"
    pairs, odd = divmod(2000 - len(link), 2)
    link += "😀" * pairs + "a" * odd
    assert len(link.encode("utf-16-le")) == 4000
    flags = dict(
        italic=True,
        underline=True,
        strikethrough=True,
        code=True,
        color="purple_background",
    )
    span = blocks.text("a", link=link, **flags)
    rich = blocks.quote([span] * 100)["quote"]["rich_text"]
    span["annotations"].clear()
    span["text"]["link"].clear()
    rich[0]["annotations"].clear()
    rich[0]["text"]["link"].clear()
    assert len(rich) == 100
    assert rich[-1]["annotations"] == flags
    assert rich[-1]["text"]["link"] == {"url": link}
    with pytest.raises(ValueError):
        blocks.text("a", link=link + "a")
    with pytest.raises(ValueError):
        blocks.text("a", color="not-a-color")


def test_builders(blocks):
    span = blocks.text("hi", bold=True, link="https://example.org")
    assert span == {
        "type": "text",
        "text": {"content": "hi", "link": {"url": "https://example.org"}},
        "annotations": {"bold": True},
    }
    for name, kind in [
        ("paragraph", "paragraph"),
        ("heading", "heading_2"),
        ("quote", "quote"),
        ("bulleted_item", "bulleted_list_item"),
        ("numbered_item", "numbered_list_item"),
        ("to_do", "to_do"),
    ]:
        body = {"rich_text": [span]}
        if kind == "to_do":
            body["checked"] = False
        assert getattr(blocks, name)((span,)) == {
            "object": "block",
            "type": kind,
            kind: body,
        }
    built = blocks.to_do([span], checked=True)
    span["text"]["content"] = "changed"
    assert built["to_do"]["rich_text"][0]["text"]["content"] == "hi"
    assert built["to_do"]["checked"] is True
    assert blocks.heading("a", level=3)["heading_3"]["rich_text"] == [blocks.text("a")]
    assert blocks.divider() == {"object": "block", "type": "divider", "divider": {}}
    assert blocks.text("😀" * 1000)["text"]["content"] == "😀" * 1000


@pytest.mark.parametrize(
    "bad",
    [
        lambda b: b.text("😀" * 1001),
        lambda b: b.text("x", bold=1),
        lambda b: b.text("x", link=" "),
        lambda b: b.text("x", link="😀" * 1001),
        lambda b: b.heading("x", level=True),
        lambda b: b.heading("x", level=4),
        lambda b: b.to_do("x", checked=1),
        lambda b: b.paragraph(["x"]),
        lambda b: b.quote([b.text("a")] * 101),
        lambda b: b.quote([{"type": "mention"}]),
        lambda b: b.quote(
            [{"type": "text", "text": {"content": "x"}, "annotations": {"italic": 1}}]
        ),
        lambda b: b.text("\ud800"),
    ],
)
def test_invalid(blocks, bad):
    with pytest.raises(ValueError):
        bad(blocks)
