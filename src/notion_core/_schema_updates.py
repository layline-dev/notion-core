"""Prepare a narrow property PATCH and check its full before/after images."""

import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote
from uuid import UUID

from notion_core import _checks, _provisioning, _responses, _write_payloads
from notion_core.schema import Schema

_Data = dict[str, Any]
_GROUPS = {"To-do", "In progress", "Complete"}


def _same(left: object, right: object) -> None:
    # Unlike Python equality, distinguish JSON booleans from numbers.
    if json.dumps(left, sort_keys=True, allow_nan=False) != json.dumps(
        right, sort_keys=True, allow_nan=False
    ):
        raise ValueError


def _label(value: object) -> str:
    name = _write_payloads._string(value)
    if not name.strip() or name != name.strip():
        raise ValueError
    return name


def _aliases(value: str) -> set[str]:
    # Compare both spellings, but never decode an ID on the wire.
    return {
        value.strip().casefold(),
        unquote(value, errors="strict").strip().casefold(),
    }


def _reserve(seen: set[str], *values: str) -> None:
    aliases = {alias for value in values for alias in _aliases(value)}
    if "" in aliases or aliases & seen:
        raise ValueError
    seen.update(aliases)


def _fields(raw: object, allowed: set[str]) -> _Data:
    if not isinstance(raw, dict) or not raw or raw.keys() - allowed:
        raise ValueError
    if "description" in raw:
        _write_payloads._string(raw["description"])
    if "color" in raw and _write_payloads._color(raw["color"]).endswith("_background"):
        raise ValueError
    return raw


def _membership(config: _Data) -> dict[str, str]:
    options = config["options"]
    if not 1 <= len(options) <= 1000:
        raise ValueError
    names: set[str] = set()
    ids = set()
    aliases: set[str] = set()
    for option in options:
        _reserve(aliases, _checks.property_id(option["id"], None))
        name = option["name"].strip().casefold()
        if name in names or _write_payloads._color(option["color"]).endswith(
            "_background"
        ):
            raise ValueError
        names.add(name)
        ids.add(option["id"])
        if option.get("description") is not None:
            _write_payloads._string(option["description"])
    groups: set[str] = set()
    members: dict[str, str] = {}
    aliases.clear()
    for group in config["groups"]:
        _reserve(aliases, _checks.property_id(group["id"], None))
        name = group["name"].strip().casefold()
        if name in groups:
            raise ValueError
        groups.add(name)
        for uid in group["option_ids"]:
            if uid in members:
                raise ValueError
            members[uid] = group["name"]
    if members.keys() != ids:
        raise ValueError
    default = config.get("default_option_id")
    if "default_option" in config:
        name_default = config["default_option"]
        by_name = {option["name"]: option["id"] for option in options}
        default = None if name_default is None else by_name[name_default]
        if config.get("default_option_id", default) != default:
            raise ValueError
    elif "default_option_id" in config and default not in ids:
        raise ValueError
    for option in options:
        uid = option["id"]
        if "group" in option and option["group"] != members[uid]:
            raise ValueError
        if "is_default" in option:
            if type(option["is_default"]) is not bool:
                raise ValueError
            if option["is_default"]:
                if (
                    "default_option" in config or default is not None
                ) and default != uid:
                    raise ValueError
                default = uid
            elif default == uid:
                raise ValueError
    return members


def _properties(
    raw: _Data, target: str, token: str, *, required_links: dict[str, str] | None = None
) -> _Data:
    _responses._check_terminal_metadata(raw)
    parent = raw["parent"]
    if (
        UUID(_checks.object_id(raw["id"], "id", token)) != UUID(target)
        or raw["in_trash"] is not False
        or raw.get("archived", False) is not False
        or set(parent) != {"type", "database_id"}
        or parent["type"] != "database_id"
        or UUID(_checks.object_id(parent["database_id"], "database_id", token))
        == UUID(target)
    ):
        raise ValueError
    props: _Data = raw["properties"]
    _provisioning.check_token(props, token)
    seen: set[str] = set()
    self_links: dict[str, str] = {}
    titles = 0
    for name, prop in props.items():
        if prop["name"] != name:
            raise ValueError
        # A title named Title may itself have ID `title`, but different
        # properties must never share an address.
        _reserve(seen, name, _checks.property_id(prop["id"], token))
        if prop["type"] == "relation":
            rel = prop["relation"]
            direction = rel["type"]
            if (
                direction not in ("dual_property", "single_property")
                or not isinstance(rel[direction], dict)
                or not _checks.is_object_id(rel["data_source_id"])
                or {"single_property", "dual_property"}.intersection(rel) != {direction}
            ):
                raise ValueError
            is_self = UUID(rel["data_source_id"]) == UUID(target)
            if is_self and UUID(rel["database_id"]) != UUID(parent["database_id"]):
                raise ValueError
            if is_self and direction == "dual_property":
                dual = rel[direction]
                other = dual["synced_property_name"]
                if other == name or dual["synced_property_id"] != props[other]["id"]:
                    raise ValueError
                self_links[name] = other
        if prop["type"] == "title":
            titles += 1
        if prop["type"] == "status":
            _membership(prop["status"])
        if prop.get("description") is not None:
            _write_payloads._string(prop["description"])
    if any(self_links.get(other) != name for name, other in self_links.items()):
        raise ValueError
    if required_links and not required_links.items() <= self_links.items():
        raise ValueError
    if titles != 1:
        raise ValueError
    return props


def _comparison_property(prop: _Data) -> _Data:
    if prop["type"] != "status":
        return prop
    # _membership checked uniqueness. Only the global array is unordered.
    config = prop["status"]
    options = {item["id"]: item for item in config["options"]}
    return {**prop, "status": {**config, "options": options}}


def _options(config: _Data, patch: _Data) -> None:
    if "default_option" not in config:
        raise ValueError
    delta = _fields(patch["status"], {"options"})["options"]
    if not isinstance(delta, list) or not delta:
        raise ValueError
    retained = {opt["id"]: {"id": opt["id"]} for opt in config["options"]}
    names = {opt["name"].strip().casefold() for opt in config["options"]}
    groups = {group["name"] for group in config["groups"]} & _GROUPS
    new = []
    for item in delta:
        if "id" in item:
            _fields(item, {"id", "color", "description", "group"})
            entry = retained[item["id"]]
            if len(entry) != 1 or len(item) == 1:
                raise ValueError
            entry.update(item)
        else:
            _fields(item, {"name", "color", "description", "group"})
            name = _label(item["name"]).casefold()
            if name in names or "color" not in item or "group" not in item:
                raise ValueError
            names.add(name)
            new.append(item)
        if "group" in item and item["group"] not in groups:
            raise ValueError
    if len(names) > 1000:
        raise ValueError
    patch["status"]["options"] = [*retained.values(), *new]


def _verify_status(before: _Data, actual: _Data, sent: _Data) -> None:
    old, current = before["status"], actual["status"]
    members = _membership(old)
    _same({**before, "status": None}, {**actual, "status": None})
    retained = {item["id"]: item for item in old["options"]}
    # _membership has already checked uniqueness. The global array need not
    # follow PATCH order, even when each group's retained members do.
    by_id = {item["id"]: item for item in current["options"]}
    by_name = {item["name"]: item for item in current["options"]}
    for change in sent["status"]["options"]:
        option = by_id[change["id"]] if "id" in change else by_name[change["name"]]
        uid = option["id"]
        fields = {k: v for k, v in change.items() if k != "group"}
        if "id" in change:
            original = retained[change["id"]]
            if "group" in original and "group" in change:
                fields["group"] = change["group"]
            _same(original | fields, option)
        elif (
            uid in retained
            or option.get("is_default", False) is not False
            or option.get("default", False) is not False
            or any(option.get(k) != v for k, v in fields.items())
            or option.get("description") != fields.get("description")
        ):
            raise ValueError
        if "group" in change:
            members[uid] = change["group"]
    _same(members, _membership(current))

    def metadata(config: _Data) -> _Data:
        groups = [{**group, "option_ids": None} for group in config["groups"]]
        return {**config, "options": None, "groups": groups}

    _same(metadata(old), metadata(current))
    # New and moved options may be interleaved, but retained members stay ordered.
    for prior, final in zip(old["groups"], current["groups"], strict=True):
        left, right = prior["option_ids"], final["option_ids"]
        retained_ids = set(left).intersection(right)
        _same(
            [i for i in left if i in retained_ids],
            [i for i in right if i in retained_ids],
        )


def _validate_select(
    definition: _Data, additions: Mapping[str, Any], name: str
) -> None:
    config = _fields(definition, {"select"})["select"]
    options = _fields(config, {"options"})["options"]
    # The JSON snapshot also serializes tuples as arrays.
    if (
        not isinstance(additions[name]["select"]["options"], list)
        or not isinstance(options, list)
        or not 1 <= len(options) <= 1000
    ):
        raise ValueError("Select options must be a list of 1 to 1000 entries")
    names: set[str] = set()
    for option in options:
        label = _label(_fields(option, {"name"})["name"])
        key = " ".join(label.split()).casefold()
        if "," in label or key in names:
            raise ValueError("Select names must be distinct and contain no commas")
        names.add(key)


def _verify_addition(prop: _Data, definition: _Data, token: str) -> None:
    kind = prop["type"]
    if kind not in definition or prop.get("description") != definition.get(
        "description"
    ):
        raise ValueError("Added property type or description differs")
    if kind == "number":
        _same(prop[kind]["format"], definition[kind]["format"])
    elif kind == "formula":
        _same(prop[kind]["expression"], definition[kind]["expression"])
    elif kind == "select":
        ids: set[str] = set()
        for item, requested in zip(
            prop[kind]["options"], definition[kind]["options"], strict=True
        ):
            _reserve(ids, _checks.property_id(item["id"], token))
            if item["name"] != requested["name"]:
                raise ValueError("Select option names or order differ")
    elif kind != "rich_text":
        raise ValueError("Unexpected added property type")


def _unchanged(original: _Data, props: _Data, *added: str) -> None:
    if props.keys() != original.keys() | set(added):
        raise ValueError("Unexpected property set in schema snapshot")
    for name, prop in original.items():
        _same(_comparison_property(prop), _comparison_property(props[name]))


def _target(prop: _Data, dest: _Data) -> _Data:
    rel: _Data = prop["relation"]
    if (
        prop["type"] != "relation"
        or UUID(rel["data_source_id"]) != UUID(dest["id"])
        or UUID(rel["database_id"]) != UUID(dest["parent"]["database_id"])
    ):
        raise ValueError("Relation target source or database differs")
    return rel


def _dual(prop: _Data, dest: _Data, name: str) -> str:
    pair = _target(prop, dest)["dual_property"]
    if pair["synced_property_name"] != name:
        raise ValueError("Reciprocal property name differs")
    return _checks.property_id(pair["synced_property_id"], None)


def _reverse_name(definition: _Data, target: str, token: str) -> str:
    rel = _fields(definition, {"relation"})["relation"]
    _fields(rel, {"type", "data_source_id", "dual_property"})
    dest = _checks.object_id(rel["data_source_id"], "data_source_id", token)
    if UUID(dest) != UUID(target) or rel["type"] != "dual_property":
        raise ValueError("Expected a dual relation to the reviewed source")
    dual = _fields(rel["dual_property"], {"synced_property_name"})
    return _label(dual["synced_property_name"])


def _check_claims(
    source: _Data,
    dest: _Data,
    name: str,
    uid: str | None = None,
    *,
    owner: str | None = None,
) -> None:
    names = _aliases(name)
    ids = _aliases(uid) if uid is not None else set()
    for key, prop in source["properties"].items():
        if key == owner or prop["type"] != "relation":
            continue
        rel = prop["relation"]
        if rel["type"] != "dual_property" or UUID(rel["data_source_id"]) != UUID(
            dest["id"]
        ):
            continue
        pair = rel["dual_property"]
        if names & _aliases(pair["synced_property_name"]) or (
            ids and ids & _aliases(pair["synced_property_id"])
        ):
            raise ValueError("Another relation claims the reciprocal name or ID")


def _check_pair(primary: _Data, related: _Data, link: _Data) -> None:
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


def _sum_binding(primary: _Data, related: _Data, definition: _Data) -> _Data:
    config: _Data = _fields(definition, {"rollup"})["rollup"]
    _fields(config, {"relation_property_id", "rollup_property_id", "function"})
    link = Schema(primary).by_id(config["relation_property_id"])
    number = Schema(related).by_id(config["rollup_property_id"])
    if config["function"] != "sum" or number.type != "number":
        raise ValueError("Rollup must sum a number property")
    _check_pair(primary, related, link.raw)
    return config | {
        "relation_property_name": link.name,
        "rollup_property_name": number.name,
    }


class _Related:
    def __init__(self, primary: _Data, related: Schema, adds: _Data, token: str):
        if not isinstance(related, Schema):
            raise ValueError("Related snapshot must be a Schema")
        self.token = token
        self.before = _provisioning._snapshot(related.raw, token)
        self.target = Schema(self.before).source_id
        props = _properties(self.before, self.target, token)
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
            self.reverse = _reverse_name(definition, self.target, token)
            seen: set[str] = set()
            for name, prop in props.items():
                _reserve(seen, name, prop["id"])
            _reserve(seen, self.reverse)
            _check_claims(primary, self.before, self.reverse)
            _check_claims(self.before, primary, self.name)

    def verify(self, prop: _Data) -> str | None:
        if self.reverse is not None:
            return _dual(prop, self.before, self.reverse)
        if prop["type"] != "rollup":
            raise ValueError("Expected a rollup property in the response")
        actual = prop["rollup"]
        for key, value in self.binding.items():
            if key.endswith("_name") and key not in actual:
                continue
            _same(actual[key], value)
        return None

    def check(self, schema: Schema, result: _Data | None = None) -> None:
        raw = schema.raw
        props = _properties(raw, self.target, self.token)
        _same(self.before["parent"], raw["parent"])
        original = self.before["properties"]
        if result is None or self.reverse is None:
            _unchanged(original, props)
            return
        _unchanged(original, props, self.reverse)
        _check_pair(result, raw, result["properties"][self.name])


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
        props = _properties(self.before, target, token)
        by_id = {p["id"]: p for p in props.values()}
        self.additions = _provisioning._snapshot(additions, token)
        self.updates = _provisioning._snapshot(updates, token)
        seen: set[str] = set()
        for uid, prop in by_id.items():
            _reserve(seen, prop["name"], uid)
        self.links: dict[str, str] = {}
        self.related: _Related | None = None
        if related is None:
            self._validate_additions(additions, seen)
        else:
            if self.updates:
                raise ValueError("Cross-source additions cannot include updates")
            self.related = _Related(self.before, related, self.additions, token)
            _reserve(seen, _label(self.related.name))
        for uid, patch in self.updates.items():
            kind = by_id[uid]["type"]
            if kind == "rich_text":
                _fields(patch, {"name", "description"})
                if "name" in patch:
                    _reserve(seen, _label(patch["name"]))
            elif kind == "status":
                _options(by_id[uid]["status"], _fields(patch, {"status"}))
            else:
                raise ValueError
        self.properties = self.additions | self.updates
        if not self.properties:
            raise ValueError
        _write_payloads.check_size({"properties": self.properties})

    def _validate_additions(self, additions: Mapping[str, Any], seen: set[str]) -> None:
        target, token = self.target, self.token
        for name, definition in self.additions.items():
            _reserve(seen, _label(name))
            if "number" in definition:
                _same(definition, {"number": {"format": "number"}})
            elif "formula" in definition:
                config = _fields(definition, {"formula"})["formula"]
                expression = _fields(config, {"expression"})["expression"]
                if not _write_payloads._string(expression).strip():
                    raise ValueError("Formula expression must not be blank")
            elif "select" in definition:
                _validate_select(definition, additions, name)
            elif "rich_text" in definition:
                _fields(definition, {"rich_text", "description"})
                if definition["rich_text"] != {}:
                    raise ValueError
            else:
                other = _reverse_name(definition, target, token)
                _reserve(seen, other)
                self.links[name], self.links[other] = other, name

    def readback(self, confirmed: _Data, schema: Schema) -> _Data:
        raw = self.check(schema)
        if self.related is not None:
            name = self.related.name
            _same(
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

    def check(self, schema: Schema, *, before: bool = False) -> _Data:
        raw = schema.raw
        props = _properties(
            raw, self.target, self.token, required_links=None if before else self.links
        )
        _same(self.before["parent"], raw["parent"])
        original = self.before["properties"]
        if before:
            _unchanged(original, props)
            return raw
        if self.related is not None:
            _unchanged(original, props, self.related.name)
            self.related.verify(props[self.related.name])
            return raw
        names = self.additions.keys() | self.links.keys()
        for name, prop in original.items():
            patch = self.updates.get(prop["id"], {})
            final = patch.get("name", name)
            names.add(final)
            if "status" in patch:
                _verify_status(prop, props[final], patch)
            else:
                _same(
                    _comparison_property(prop | patch),
                    _comparison_property(props[final]),
                )
        if props.keys() != names:
            raise ValueError
        for name, definition in self.additions.items():
            if name not in self.links:
                _verify_addition(props[name], definition, self.token)
        return raw
