"""Pure builders for native Notion text spans and child blocks."""

from typing import Any

from notion_core import _write_payloads as _payloads

__all__ = [
    "text",
    "paragraph",
    "heading",
    "bulleted_item",
    "numbered_item",
    "to_do",
    "quote",
    "divider",
]


def text(
    content: str,
    *,
    link: str | None = None,
    bold: bool = False,
    italic: bool = False,
    strikethrough: bool = False,
    underline: bool = False,
    code: bool = False,
    color: str | None = None,
) -> dict[str, Any]:
    """Build a single text span; never split or truncate it."""
    data: dict[str, Any] = {"content": content}
    if link is not None:
        data["link"] = {"url": link}
    raw: dict[str, Any] = {"type": "text", "text": data}
    flags = dict(
        bold=bold,
        italic=italic,
        strikethrough=strikethrough,
        underline=underline,
        code=code,
    )
    style: dict[str, Any] = {k: v for k, v in flags.items() if v is not False}
    if color is not None:
        style["color"] = color
    if style:
        raw["annotations"] = style
    return _payloads.span(raw)


def _block(kind: str, content: _payloads.Content, **fields: Any) -> dict[str, Any]:
    rich = [text(content)] if isinstance(content, str) else _payloads.spans(content)
    return {"object": "block", "type": kind, kind: {"rich_text": rich, **fields}}


def paragraph(content: _payloads.Content) -> dict[str, Any]:
    return _block("paragraph", content)


def heading(content: _payloads.Content, *, level: int = 2) -> dict[str, Any]:
    if type(level) is not int or level not in (1, 2, 3):
        raise ValueError
    return _block(f"heading_{level}", content)


def bulleted_item(content: _payloads.Content) -> dict[str, Any]:
    return _block("bulleted_list_item", content)


def numbered_item(content: _payloads.Content) -> dict[str, Any]:
    return _block("numbered_list_item", content)


def to_do(content: _payloads.Content, *, checked: bool = False) -> dict[str, Any]:
    if not isinstance(checked, bool):
        raise ValueError
    return _block("to_do", content, checked=checked)


def quote(content: _payloads.Content) -> dict[str, Any]:
    return _block("quote", content)


def divider() -> dict[str, Any]:
    return {"object": "block", "type": "divider", "divider": {}}
