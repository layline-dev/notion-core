"""Prepare a narrow property PATCH and check its full before/after images."""

from collections.abc import Mapping
from typing import Any

from notion_core import _checks, _provisioning, _write_payloads
from notion_core._schema_relations import Related, reverse_name
from notion_core._schema_rules import (
    Data,
    allowed_fields,
    checked_label,
    comparison_property,
    require_same,
    reserve,
    snapshot_properties,
    unchanged,
)
from notion_core._schema_status import merge_options, verify_status
from notion_core.schema import Schema


def _validate_select(definition: Data, additions: Mapping[str, Any], name: str) -> None:
    config = allowed_fields(definition, {"select"})["select"]
    options = allowed_fields(config, {"options"})["options"]
    # The JSON snapshot also serializes tuples as arrays.
    if (
        not isinstance(additions[name]["select"]["options"], list)
        or not isinstance(options, list)
        or not 1 <= len(options) <= 1000
    ):
        raise ValueError("Select options must be a list of 1 to 1000 entries")
    names: set[str] = set()
    for option in options:
        label = checked_label(allowed_fields(option, {"name"})["name"])
        key = " ".join(label.split()).casefold()
        if "," in label or key in names:
            raise ValueError("Select names must be distinct and contain no commas")
        names.add(key)


def _verify_addition(prop: Data, definition: Data, token: str) -> None:
    kind = prop["type"]
    if kind not in definition or prop.get("description") != definition.get(
        "description"
    ):
        raise ValueError("Added property type or description differs")
    if kind == "number":
        require_same(prop[kind]["format"], definition[kind]["format"])
    elif kind == "formula":
        require_same(prop[kind]["expression"], definition[kind]["expression"])
    elif kind == "select":
        ids: set[str] = set()
        for item, requested in zip(
            prop[kind]["options"], definition[kind]["options"], strict=True
        ):
            reserve(ids, _checks.property_id(item["id"], token))
            if item["name"] != requested["name"]:
                raise ValueError("Select option names or order differ")
    elif kind != "rich_text":
        raise ValueError("Unexpected added property type")


class Plan:
    """Detached request plus the expectations used on both response paths."""

    def __init__(
        self,
        target: str,
        expected: Schema,
        additions: Mapping[str, Any],
        updates: Mapping[str, Any],
        token: str,
        related: Schema | None = None,
    ) -> None:
        if not isinstance(expected, Schema):
            raise ValueError
        self.target = target
        self.token = token
        self.before = _provisioning._snapshot(expected.raw, token)
        Schema(self.before)
        props = snapshot_properties(self.before, target, token)
        by_id = {p["id"]: p for p in props.values()}
        self.additions = _provisioning._snapshot(additions, token)
        self.updates = _provisioning._snapshot(updates, token)
        seen: set[str] = set()
        for uid, prop in by_id.items():
            reserve(seen, prop["name"], uid)
        self.links: dict[str, str] = {}
        self.related: Related | None = None
        if related is None:
            self._validate_additions(additions, seen)
        else:
            if self.updates:
                raise ValueError("Cross-source additions cannot include updates")
            self.related = Related(self.before, related, self.additions, token)
            reserve(seen, checked_label(self.related.name))
        for uid, patch in self.updates.items():
            kind = by_id[uid]["type"]
            if kind == "rich_text":
                allowed_fields(patch, {"name", "description"})
                if "name" in patch:
                    reserve(seen, checked_label(patch["name"]))
            elif kind == "status":
                merge_options(by_id[uid]["status"], allowed_fields(patch, {"status"}))
            else:
                raise ValueError
        self.properties = self.additions | self.updates
        if not self.properties:
            raise ValueError
        _write_payloads.check_size({"properties": self.properties})

    def _validate_additions(self, additions: Mapping[str, Any], seen: set[str]) -> None:
        target, token = self.target, self.token
        for name, definition in self.additions.items():
            reserve(seen, checked_label(name))
            if "number" in definition:
                require_same(definition, {"number": {"format": "number"}})
            elif "formula" in definition:
                config = allowed_fields(definition, {"formula"})["formula"]
                expression = allowed_fields(config, {"expression"})["expression"]
                if not _write_payloads._string(expression).strip():
                    raise ValueError("Formula expression must not be blank")
            elif "select" in definition:
                _validate_select(definition, additions, name)
            elif "rich_text" in definition:
                allowed_fields(definition, {"rich_text", "description"})
                if definition["rich_text"] != {}:
                    raise ValueError
            else:
                other = reverse_name(definition, target, token)
                reserve(seen, other)
                self.links[name], self.links[other] = other, name

    def readback(self, confirmed: Data, schema: Schema) -> Data:
        raw = self.check(schema)
        if self.related is not None:
            name = self.related.name
            require_same(
                self.related.verify(confirmed["properties"][name]),
                self.related.verify(raw["properties"][name]),
            )
        # Provider metadata can appear on newly created entries. Bind the
        # assigned identities across both responses independently of it.
        for name, prop in raw["properties"].items():
            receipt = confirmed["properties"][name]
            if prop["id"] != receipt["id"]:
                raise ValueError
            kind = prop["type"]
            if kind in ("status", "select"):
                assigned = {
                    item["name"]: item["id"] for item in receipt[kind]["options"]
                }
                for item in prop[kind]["options"]:
                    if assigned[item["name"]] != item["id"]:
                        raise ValueError
        return raw

    def check(self, schema: Schema, *, before: bool = False) -> Data:
        raw = schema.raw
        props = snapshot_properties(
            raw, self.target, self.token, required_links=None if before else self.links
        )
        require_same(self.before["parent"], raw["parent"])
        original = self.before["properties"]
        if before:
            unchanged(original, props)
            return raw
        if self.related is not None:
            unchanged(original, props, self.related.name)
            self.related.verify(props[self.related.name])
            return raw
        names = self.additions.keys() | self.links.keys()
        for name, prop in original.items():
            patch = self.updates.get(prop["id"], {})
            final = patch.get("name", name)
            names.add(final)
            if "status" in patch:
                verify_status(prop, props[final], patch)
            else:
                require_same(
                    comparison_property(prop | patch),
                    comparison_property(props[final]),
                )
        if props.keys() != names:
            raise ValueError
        for name, definition in self.additions.items():
            if name not in self.links:
                _verify_addition(props[name], definition, self.token)
        return raw
