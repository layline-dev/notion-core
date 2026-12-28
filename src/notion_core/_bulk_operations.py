"""Offline snapshots for independent Writer calls. Imported only by bulk."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from notion_core import (
    _checks,
    _provisioning,
    _responses,
    _schema_updates,
    _write_requests,
)
from notion_core import _write_payloads as _payloads
from notion_core.schema import Schema

_Data = Mapping[str, Any]


@dataclass(frozen=True, slots=True, repr=False)
class Create:
    key: str
    parent: Mapping[str, str]
    raw_properties: _Data
    children: Sequence[_Data] | None = None


@dataclass(frozen=True, slots=True, repr=False)
class Update:
    key: str
    page_id: str
    raw_properties: _Data


@dataclass(frozen=True, slots=True, repr=False)
class AppendChildren:
    key: str
    parent_id: str
    children: Sequence[_Data]
    after: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class UpdateBlock:
    key: str
    block_id: str
    raw_block: _Data


@dataclass(frozen=True, slots=True, repr=False)
class UpdateSchema:
    key: str
    data_source_id: str
    expected: Schema
    additions: _Data
    updates: _Data


@dataclass(frozen=True, slots=True, repr=False)
class CreateView:
    key: str
    database_id: str
    data_source_id: str
    raw_view: _Data


@dataclass(frozen=True, slots=True, repr=False)
class CreateLinkedView:
    key: str
    parent_page_id: str
    data_source_id: str
    raw_view: _Data
    after_block_id: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class UpdateView:
    key: str
    view_id: str
    raw_changes: _Data


Item = (
    Create
    | Update
    | AppendChildren
    | UpdateBlock
    | UpdateSchema
    | CreateView
    | CreateLinkedView
    | UpdateView
)


def completion(value: dict[str, Any]) -> None:
    _responses.check_request_status(value)
    for metadata in (value, value.get("request_status", {})):
        _responses.check_terminal_metadata(metadata)
        for marker in ("incomplete", "is_incomplete"):
            if metadata.get(marker, False) is not False:
                raise ValueError


def schema_identity(raw: dict[str, Any], token: str) -> None:
    completion(raw)
    if {"page_id", "view_id", "block_id", "parent_id"} & raw.keys():
        raise ValueError
    if "data_source_id" in raw:
        _responses.identity(raw["data_source_id"], token, raw["id"])
    _responses.parent_uuid(raw, "database_id", token, None)


def _check_uploads(value: object) -> None:
    if isinstance(value, dict):
        if "file_upload" in value or value.get("type") == "file_upload":
            raise ValueError
        for child in value.values():
            _check_uploads(child)
    elif isinstance(value, list):
        for child in value:
            _check_uploads(child)


def _children(values: Sequence[_Data], token: str) -> list[dict[str, Any]]:
    children = _payloads.children(values)
    _provisioning.check_token(children, token)
    _check_uploads(children)
    return children


class Identities:
    """Reserve all planned IDs before dispatch; refine append parents on receipt."""

    def __init__(self, token: str) -> None:
        self.token = token
        self.roles: dict[UUID, str] = {}
        self.targets: set[UUID] = set()
        self.created: set[UUID] = set()
        self.databases: dict[UUID, UUID] = {}

    def reserve(
        self, uid: str, role: str, *, new: bool = False, update: bool = False
    ) -> str:
        uid = _checks.object_id(uid, role, self.token)
        identity = UUID(uid)
        # Independent calls can share existing resources, but a fresh ID
        # cannot appear even as a parent of a later, pre-existing resource.
        if identity in self.created:
            raise ValueError
        known = self.roles.get(identity)
        if new:
            if known is not None:
                raise ValueError
            self.created.add(identity)
            return uid
        if known is not None and known != role:
            if {known, role} not in (
                {"parent_id", "page_id"},
                {"parent_id", "block_id"},
            ):
                raise ValueError
            if role == "parent_id":
                role = known
        self.roles[identity] = role
        if update:
            if identity in self.targets:
                raise ValueError
            self.targets.add(identity)
        return uid

    def owner(self, source: str, database: str) -> None:
        self.reserve(source, "data_source_id")
        self.reserve(database, "database_id")
        if self.databases.setdefault(UUID(source), UUID(database)) != UUID(database):
            raise ValueError

    def anchor(self, value: str | None) -> str | None:
        return None if value is None else self.reserve(value, "block_id")


def detach(item: Item, ids: Identities, version: str) -> Item:
    key, token = item.key, ids.token
    if isinstance(item, (Create, Update)):
        props = _write_requests.page_properties(item.raw_properties)
        if not props:
            raise ValueError
        _provisioning.check_token(props, token)
        for prop in props.values():
            _check_uploads(prop)
        body: dict[str, Any] = {"properties": props}
        if isinstance(item, Update):
            _payloads.check_size(body)
            return Update(key, ids.reserve(item.page_id, "page_id", update=True), props)
        parent = _write_requests.page_parent(item.parent, token)
        ids.reserve(parent["data_source_id"], "data_source_id")
        body["parent"] = parent
        if item.children is not None:
            body["children"] = _children(item.children, token)
        _payloads.check_size(body)
        return Create(key, parent, props, body.get("children"))
    if isinstance(item, AppendChildren):
        target = ids.reserve(item.parent_id, "parent_id")
        children = _children(item.children, token)
        after = ids.anchor(item.after)
        _write_requests.append_body(target, children, after, version)
        return AppendChildren(key, target, children, after)
    if isinstance(item, UpdateBlock):
        target = ids.reserve(item.block_id, "block_id", update=True)
        patch = _payloads.update(item.raw_block)
        _provisioning.check_token(patch, token)
        _check_uploads(patch)
        return UpdateBlock(key, target, patch)
    if isinstance(item, UpdateSchema):
        target = ids.reserve(item.data_source_id, "data_source_id", update=True)
        # Plan expands status deltas. Keep the detached *original* deltas for
        # Writer, not the already expanded wire payload.
        additions = _provisioning._snapshot(item.additions, token)
        updates = _provisioning._snapshot(item.updates, token)
        plan = _schema_updates.Plan(target, item.expected, additions, updates, token)
        schema_identity(plan.before, token)
        ids.owner(target, plan.before["parent"]["database_id"])
        return UpdateSchema(key, target, Schema(plan.before), additions, updates)
    if isinstance(item, UpdateView):
        target = ids.reserve(item.view_id, "view_id", update=True)
        changes = _provisioning.view(item.raw_changes, token, creating=False)
        _payloads.check_size(changes)
        return UpdateView(key, target, changes)
    source = ids.reserve(item.data_source_id, "data_source_id")
    if isinstance(item, CreateLinkedView):
        page = ids.reserve(item.parent_page_id, "page_id")
        after = ids.anchor(item.after_block_id)
        view, _ = _provisioning.linked_view(page, source, item.raw_view, after, token)
        del view["create_database"], view["data_source_id"]
        return CreateLinkedView(key, page, source, view, after)
    database = ids.reserve(item.database_id, "database_id")
    ids.owner(source, database)
    view = _provisioning.view(item.raw_view, token, creating=True)
    _payloads.check_size(dict(view, database_id=database, data_source_id=source))
    return CreateView(key, database, source, view)
