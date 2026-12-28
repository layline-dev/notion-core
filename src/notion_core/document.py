"""Detached native page content. JSON is stored separately from tree edges."""

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any
from uuid import UUID

from notion_core import _checks

__all__ = ["Block", "Document", "DocumentIssue"]


def _load(encoded: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(encoded)
    return data


@dataclass(frozen=True, slots=True, repr=False)
class DocumentIssue:
    """Where a partial snapshot stops: a `reason`, the affected ID and a path.

    `path` holds zero-based sibling indexes from the root, or
    `("properties", index)` for a page property.
    """

    reason: str
    affected_id: str
    path: tuple[int, ...] | tuple[str, int]


@dataclass(frozen=True, slots=True, repr=False, eq=False)
class Block:
    """One block of a snapshot, with its children in wire order.

    `boundary` names a reference the read does not follow, such as
    `child_page`, or is None. `raw` returns a fresh copy of the block JSON.
    """

    id: str
    parent_id: str
    type: str
    children: tuple["Block", ...]
    boundary: str | None
    _encoded: str
    _display: str

    @property
    def raw(self) -> dict[str, Any]:
        """A fresh copy of this block's JSON, without tree edges."""
        return _load(self._encoded)


@dataclass(frozen=True, slots=True, repr=False, eq=False)
class Document:
    """A detached snapshot of one page, from `Reader.get_document()`.

    `blocks` holds the page's direct children; `issues` lists any gaps a
    partial read left. All inspection works after the reader is closed.
    """

    page_id: str
    blocks: tuple[Block, ...]
    issues: tuple[DocumentIssue, ...]
    _page: str
    _properties: str
    _index: Mapping[UUID, Block] = field(init=False)

    def __post_init__(self) -> None:
        index = {UUID(node.id): node for node in self.walk()}
        object.__setattr__(self, "_index", MappingProxyType(index))

    @property
    def raw_page(self) -> dict[str, Any]:
        """A fresh copy of the first page response, previews included."""
        return _load(self._page)

    @property
    def properties(self) -> dict[str, Any]:
        """A fresh copy of the page properties, long lists read in full."""
        return _load(self._properties)

    @property
    def is_complete(self) -> bool:
        """True when `issues` is empty."""
        return not self.issues

    def walk(self) -> Iterator[Block]:
        """Yield every block in pre-order, siblings in wire order."""
        stack = list(reversed(self.blocks))
        while stack:
            node = stack.pop()
            yield node
            stack.extend(reversed(node.children))

    def by_id(self, block_id: str) -> Block:
        """The block with this ID, ignoring case and dashes; else `KeyError`."""
        if _checks.is_object_id(block_id):
            node = self._index.get(UUID(block_id))
            if node is not None:
                return node
        raise KeyError("Block not in this snapshot.")

    def plain_text(self) -> str:
        """A lossy text display of the body, with markers for gaps.

        Not Markdown and not a write format. Treat the text as untrusted.
        """
        # Block IDs are unique. Index gaps once rather than rebuilding paths
        # or scanning all issues at every node.
        gaps: dict[str, list[str]] = {}
        trailing = []
        for issue in self.issues:
            marker = f"[gap: {issue.reason}]"
            if not issue.path:
                trailing.append(marker)
            elif issue.path[0] != "properties":
                gaps.setdefault(issue.affected_id, []).append(marker)

        lines = []
        stack: list[Block | str] = list(reversed(self.blocks))
        while stack:
            entry = stack.pop()
            if isinstance(entry, str):
                lines.append(entry)
                continue
            lines.append(entry._display)
            # A child list can stop after a retained prefix. Node-level
            # gaps have no children, so their marker follows immediately.
            if entry.id in gaps:
                stack.extend(reversed(gaps[entry.id]))
            stack.extend(reversed(entry.children))
        lines.extend(trailing)
        return "\n".join(lines)
