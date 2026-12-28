"""Checks on data source snapshots shared by schema update plans."""

import json
from typing import Any
from urllib.parse import unquote
from uuid import UUID

from notion_core import _checks, _provisioning, _responses, _write_payloads

Data = dict[str, Any]


def require_same(left: object, right: object) -> None:
    # Unlike Python equality, distinguish JSON booleans from numbers.
    if json.dumps(left, sort_keys=True, allow_nan=False) != json.dumps(
        right, sort_keys=True, allow_nan=False
    ):
        raise ValueError


def checked_label(value: object) -> str:
    name = _write_payloads._string(value)
    if not name.strip() or name != name.strip():
        raise ValueError
    return name


def spellings(value: str) -> set[str]:
    # Compare both spellings, but never decode an ID on the wire.
    return {
        value.strip().casefold(),
        unquote(value, errors="strict").strip().casefold(),
    }


def reserve(seen: set[str], *values: str) -> None:
    aliases = {alias for value in values for alias in spellings(value)}
    if "" in aliases or aliases & seen:
        raise ValueError
    seen.update(aliases)


def allowed_fields(raw: object, allowed: set[str]) -> Data:
    if not isinstance(raw, dict) or not raw or raw.keys() - allowed:
        raise ValueError
    if "description" in raw:
        _write_payloads._string(raw["description"])
    if "color" in raw and _write_payloads._color(raw["color"]).endswith("_background"):
        raise ValueError
    return raw


def membership(config: Data) -> dict[str, str]:
    options = config["options"]
    if not 1 <= len(options) <= 1000:
        raise ValueError
    names: set[str] = set()
    ids = set()
    aliases: set[str] = set()
    for option in options:
        reserve(aliases, _checks.property_id(option["id"], None))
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
        reserve(aliases, _checks.property_id(group["id"], None))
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


def snapshot_properties(
    raw: Data, target: str, token: str, *, required_links: dict[str, str] | None = None
) -> Data:
    _responses.check_terminal_metadata(raw)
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
    props: Data = raw["properties"]
    _provisioning.check_token(props, token)
    seen: set[str] = set()
    self_links: dict[str, str] = {}
    titles = 0
    for name, prop in props.items():
        if prop["name"] != name:
            raise ValueError
        # A title named Title may itself have ID `title`, but different
        # properties must never share an address.
        reserve(seen, name, _checks.property_id(prop["id"], token))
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
            membership(prop["status"])
        if prop.get("description") is not None:
            _write_payloads._string(prop["description"])
    if any(self_links.get(other) != name for name, other in self_links.items()):
        raise ValueError
    if required_links and not required_links.items() <= self_links.items():
        raise ValueError
    if titles != 1:
        raise ValueError
    return props


def comparison_property(prop: Data) -> Data:
    if prop["type"] != "status":
        return prop
    # membership checked uniqueness. Only the global array is unordered.
    config = prop["status"]
    options = {item["id"]: item for item in config["options"]}
    return {**prop, "status": {**config, "options": options}}


def unchanged(original: Data, props: Data, *added: str) -> None:
    if props.keys() != original.keys() | set(added):
        raise ValueError("Unexpected property set in schema snapshot")
    for name, prop in original.items():
        require_same(comparison_property(prop), comparison_property(props[name]))
