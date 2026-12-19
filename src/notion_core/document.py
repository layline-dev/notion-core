"""Detached native page content. JSON is stored separately from tree edges."""

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any
from uuid import UUID

from notion_core import _checks


def _load(encoded: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(encoded)
    return data


@dataclass(frozen=True, slots=True, repr=False)
class DocumentIssue:
    reason: str
    affected_id: str
    path: tuple[int, ...] | tuple[str, int]


@dataclass(frozen=True, slots=True, repr=False, eq=False)
class Block:
    id: str
    parent_id: str
    type: str
    children: tuple["Block", ...]
    boundary: str | None
    _encoded: str
    _display: str

    @property
    def raw(self) -> dict[str, Any]:
        return _load(self._encoded)


@dataclass(frozen=True, slots=True, repr=False, eq=False)
class Document:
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
        return _load(self._page)

    @property
    def properties(self) -> dict[str, Any]:
        return _load(self._properties)

    @property
    def is_complete(self) -> bool:
        return not self.issues

    def walk(self) -> Iterator[Block]:
        stack = list(reversed(self.blocks))
        while stack:
            node = stack.pop()
            yield node
            stack.extend(reversed(node.children))

    def by_id(self, block_id: str) -> Block:
        if _checks.is_object_id(block_id):
            node = self._index.get(UUID(block_id))
            if node is not None:
                return node
        raise KeyError("Block not in this snapshot.")

    def plain_text(self) -> str:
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
