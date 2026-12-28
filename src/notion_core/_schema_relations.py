"""Rules for relations and rollups that span two data sources."""

from uuid import UUID

from notion_core import _checks, _provisioning
from notion_core._schema_rules import (
    Data,
    allowed_fields,
    checked_label,
    require_same,
    reserve,
    snapshot_properties,
    spellings,
    unchanged,
)
from notion_core.schema import Schema


def _target(prop: Data, dest: Data) -> Data:
    rel: Data = prop["relation"]
    if (
        prop["type"] != "relation"
        or UUID(rel["data_source_id"]) != UUID(dest["id"])
        or UUID(rel["database_id"]) != UUID(dest["parent"]["database_id"])
    ):
        raise ValueError("Relation target source or database differs")
    return rel


def _dual(prop: Data, dest: Data, name: str) -> str:
    pair = _target(prop, dest)["dual_property"]
    if pair["synced_property_name"] != name:
        raise ValueError("Reciprocal property name differs")
    return _checks.property_id(pair["synced_property_id"], None)


def reverse_name(definition: Data, target: str, token: str) -> str:
    rel = allowed_fields(definition, {"relation"})["relation"]
    allowed_fields(rel, {"type", "data_source_id", "dual_property"})
    dest = _checks.object_id(rel["data_source_id"], "data_source_id", token)
    if UUID(dest) != UUID(target) or rel["type"] != "dual_property":
        raise ValueError("Expected a dual relation to the related source")
    dual = allowed_fields(rel["dual_property"], {"synced_property_name"})
    return checked_label(dual["synced_property_name"])


def _check_claims(
    source: Data,
    dest: Data,
    name: str,
    uid: str | None = None,
    *,
    owner: str | None = None,
) -> None:
    names = spellings(name)
    ids = spellings(uid) if uid is not None else set()
    for key, prop in source["properties"].items():
        if key == owner or prop["type"] != "relation":
            continue
        rel = prop["relation"]
        if rel["type"] != "dual_property" or UUID(rel["data_source_id"]) != UUID(
            dest["id"]
        ):
            continue
        pair = rel["dual_property"]
        if names & spellings(pair["synced_property_name"]) or (
            ids and ids & spellings(pair["synced_property_id"])
        ):
            raise ValueError("Another relation claims the reciprocal name or ID")


def _check_pair(primary: Data, related: Data, link: Data) -> None:
    rel = _target(link, related)
    if rel["type"] == "single_property":
        _check_claims(related, primary, link["name"], link["id"])
        return
    name = rel["dual_property"]["synced_property_name"]
    reverse = related["properties"][name]
    if (
        _dual(link, related, name) != reverse["id"]
        or _dual(reverse, primary, link["name"]) != link["id"]
    ):
        raise ValueError("Reciprocal property IDs do not match")
    _check_claims(related, primary, link["name"], link["id"], owner=name)
    _check_claims(primary, related, name, reverse["id"], owner=link["name"])


def _sum_binding(primary: Data, related: Data, definition: Data) -> Data:
    config: Data = allowed_fields(definition, {"rollup"})["rollup"]
    allowed_fields(config, {"relation_property_id", "rollup_property_id", "function"})
    link = Schema(primary).by_id(config["relation_property_id"])
    number = Schema(related).by_id(config["rollup_property_id"])
    if config["function"] != "sum" or number.type != "number":
        raise ValueError("Rollup must sum a number property")
    _check_pair(primary, related, link.raw)
    return config | {
        "relation_property_name": link.name,
        "rollup_property_name": number.name,
    }


class Related:
    def __init__(self, primary: Data, related: Schema, adds: Data, token: str):
        if not isinstance(related, Schema):
            raise ValueError("Related snapshot must be a Schema")
        self.token = token
        self.before = _provisioning._snapshot(related.raw, token)
        self.target = Schema(self.before).source_id
        props = snapshot_properties(self.before, self.target, token)
        ids = {UUID(primary["id"]), UUID(self.target)}
        if len(ids) != 2 or any(
            UUID(raw["parent"]["database_id"]) in ids for raw in (primary, self.before)
        ):
            raise ValueError("Source IDs must differ from each other and parent IDs")
        ((self.name, definition),) = adds.items()
        self.reverse: str | None = None
        if "rollup" in definition:
            self.binding = _sum_binding(primary, self.before, definition)
        else:
            self.reverse = reverse_name(definition, self.target, token)
            seen: set[str] = set()
            for name, prop in props.items():
                reserve(seen, name, prop["id"])
            reserve(seen, self.reverse)
            _check_claims(primary, self.before, self.reverse)
            _check_claims(self.before, primary, self.name)

    def verify(self, prop: Data) -> str | None:
        if self.reverse is not None:
            return _dual(prop, self.before, self.reverse)
        if prop["type"] != "rollup":
            raise ValueError("Expected a rollup property in the response")
        actual = prop["rollup"]
        for key, value in self.binding.items():
            if key.endswith("_name") and key not in actual:
                continue
            require_same(actual[key], value)
        return None

    def check(self, schema: Schema, result: Data | None = None) -> None:
        raw = schema.raw
        props = snapshot_properties(raw, self.target, self.token)
        require_same(self.before["parent"], raw["parent"])
        original = self.before["properties"]
        if result is None or self.reverse is None:
            unchanged(original, props)
            return
        unchanged(original, props, self.reverse)
        _check_pair(result, raw, result["properties"][self.name])
