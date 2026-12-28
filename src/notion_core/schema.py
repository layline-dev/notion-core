"""Local snapshots of Notion data source definitions."""

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from notion_core import _checks, _responses
from notion_core._errors import ReadError

__all__ = ["Change", "Property", "Schema"]

_SHORT = {"url": 2000, "email": 200, "phone_number": 200}
_CHOICE = ("select", "multi_select", "status")
_READ_ONLY = {
    "formula",
    "rollup",
    "created_time",
    "last_edited_time",
    "created_by",
    "last_edited_by",
    "unique_id",
    "button",
    "verification",
}
# The same dispatch table drives introspection and local encoding.
_ENCODING = {
    "title": "text",
    "rich_text": "text",
    "number": "number",
    "checkbox": "checkbox",
    "date": "date",
    "people": "ids",
    "relation": "ids",
    **dict.fromkeys(_CHOICE, "choice"),
    **dict.fromkeys(_SHORT, "short"),
}


def _label(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected a nonempty schema label.")
    return value


def _entries(items: object) -> dict[str, str]:
    if not isinstance(items, list):
        raise ValueError("Expected an array of options or groups.")
    ids = set()
    names: dict[str, str] = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Expected an option or group object.")
        key = _label(item.get("id"))
        name = _label(item.get("name"))
        if key in ids or name in names:
            raise ValueError("Ambiguous option or group.")
        ids.add(key)
        names[name] = key
    return names


@dataclass(frozen=True)
class Property:
    """A detached definition. Configuration includes any unknown fields."""

    name: str
    id: str
    type: str
    raw: dict[str, Any] = field(repr=False)

    @property
    def writable(self) -> bool:
        """Native encoding support, not the caller's permissions."""
        return self.type in _ENCODING

    @property
    def read_only(self) -> bool:
        return self.type in _READ_ONLY

    @property
    def unsupported(self) -> bool:
        return not self.writable and not self.read_only

    @property
    def config(self) -> dict[str, Any]:
        config: dict[str, Any] = self.raw[self.type]
        return config

    @property
    def options(self) -> list[dict[str, Any]]:
        return list(self.config["options"]) if self.type in _CHOICE else []

    @property
    def groups(self) -> list[dict[str, Any]]:
        return list(self.config.get("groups", [])) if self.type == "status" else []


def _property(name: str, raw: object) -> tuple[Property, dict[str, str] | None]:
    if not isinstance(raw, dict) or raw.get("name", name) != name:
        raise ValueError("Expected a property matching its name.")
    kind = _label(raw.get("type"))
    config = raw.get(kind)
    if not isinstance(config, dict):
        raise ValueError("Expected a property configuration.")
    option_ids = _entries(config.get("options")) if kind in _CHOICE else None
    if kind == "status":
        groups = config.get("groups", [])
        _entries(groups)
        for group in groups:
            members = group.get("option_ids", [])
            if not isinstance(members, list) or not all(
                isinstance(m, str) and m.strip() for m in members
            ):
                raise ValueError("Invalid status group membership.")
    if kind == "relation":
        for key in ("data_source_id", "database_id"):
            if key in config and not _checks.is_object_id(config[key]):
                raise ValueError("Invalid relation target.")
    prop = Property(
        _label(name), _checks.property_id(raw.get("id"), token=None), kind, raw
    )
    return prop, option_ids


class Schema:
    """A defensive snapshot constructed from a raw data source, without I/O."""

    def __init__(self, source: dict[str, Any]) -> None:
        try:
            _responses.single(source, "data_source")
            self._raw = deepcopy(source)
            self._names: dict[str, Property] = {}
            self._ids: dict[str, Property] = {}
            self._index()
            return
        except ReadError:
            pass
        raise ValueError("Expected a complete data source.")

    def _index(self) -> None:
        properties = self._raw.get("properties")
        if not _checks.is_object_id(self._raw.get("id")) or not isinstance(
            properties, dict
        ):
            raise ValueError("Expected a source ID and properties object.")
        self._option_ids: dict[str, dict[str, str]] = {}
        for name, raw in properties.items():
            prop, option_ids = _property(name, raw)
            if prop.id in self._ids:
                raise ValueError("Duplicate property ID.")
            self._names[name] = self._ids[prop.id] = prop
            if option_ids is not None:
                self._option_ids[name] = option_ids

    def _property_type(self, name: str) -> str | None:
        prop = self._names.get(name)
        return prop.type if prop is not None else None

    def _option_id(self, name: str, option: str) -> str | None:
        return self._option_ids[name].get(option)

    @property
    def source_id(self) -> str:
        return str(self._raw["id"])

    @property
    def raw(self) -> dict[str, Any]:
        return deepcopy(self._raw)

    @property
    def properties(self) -> dict[str, Property]:
        return deepcopy(self._names)

    def by_name(self, name: str) -> Property:
        return deepcopy(self._names[name])

    def by_id(self, property_id: str) -> Property:
        return deepcopy(self._ids[property_id])

    def by_type(self, kind: str) -> tuple[Property, ...]:
        return tuple(deepcopy(p) for p in self._names.values() if p.type == kind)

    def _matches(self, source_id: str) -> bool:
        return UUID(self.source_id) == UUID(source_id)

    def diff(self, newer: "Schema") -> tuple["Change", ...]:
        """Compare definitions by exact property ID within one source only."""
        same = self._matches(newer.source_id)
        changes = []
        for key, before in self._ids.items():
            after = newer._ids.get(key) if same else None
            if after is None:
                changes.append(Change("removed", before, None))
                continue
            if before.name != after.name:
                changes.append(Change("renamed", before, after))
            if before.type != after.type:
                changes.append(Change("type", before, after))
                continue
            if before.type in _CHOICE and not _same_json(
                before.config["options"], after.config["options"]
            ):
                changes.append(Change("options", before, after))
            if not _same_json(_settings(before), _settings(after)):
                changes.append(Change("config", before, after))
        for key, prop in newer._ids.items():
            if not same or key not in self._ids:
                changes.append(Change("added", None, prop))
        return deepcopy(tuple(changes))


@dataclass(frozen=True)
class Change:
    """One difference from `Schema.diff()`: its `kind` and the definitions.

    `before` is None for an added property, `after` for a removed one.
    """

    kind: str
    before: Property | None
    after: Property | None


def _same_json(left: object, right: object) -> bool:
    """JSON objects are unordered; arrays are ordered and booleans aren't numbers."""
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _same_json(left[key], right[key]) for key in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _same_json(a, b) for a, b in zip(left, right, strict=True)
        )
    return isinstance(left, bool) == isinstance(right, bool) and left == right


def _settings(prop: Property) -> dict[str, Any]:
    # Include description and future metadata, but classify options separately.
    raw = prop.raw.copy()
    raw.pop("name", None)
    if prop.type in _CHOICE:
        raw[prop.type] = {k: v for k, v in prop.config.items() if k != "options"}
    return raw
