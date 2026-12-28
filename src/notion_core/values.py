"""Explicit local property conversions. No client, caching or implicit reads."""

import math
import re
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from notion_core._checks import is_object_id
from notion_core._errors import ReadError
from notion_core._responses import check_request_status
from notion_core.schema import _ENCODING, _READ_ONLY, _SHORT, Schema

__all__ = ["DateRange", "decode", "encode", "validate"]

_ARRAY_LIMIT = 100


@dataclass(frozen=True)
class DateRange:
    """Inclusive endpoints, either both dates or both datetimes."""

    start: date
    end: date


def validate(schema: Schema, values: Mapping[str, object]) -> None:
    """Check just the supplied properties, raising ValueError on failure."""
    encode(schema, values)


def encode(schema: Schema, values: Mapping[str, object]) -> dict[str, dict[str, Any]]:
    """Return raw_properties for a writer; select existing options by ID."""
    if not isinstance(values, Mapping):
        raise ValueError("Expected a mapping of property names to values.")
    result = {}
    for name, value in values.items():
        kind = schema._property_type(name) if isinstance(name, str) else None
        if kind is None:
            raise ValueError("Unknown property name.")
        result[name] = {kind: _encode(schema, name, kind, value)}
    return result


def _encode(schema: Schema, name: str, kind: str, value: object) -> object:
    codec = _ENCODING.get(kind)
    if codec == "text":
        return _text(value)
    if codec == "number":
        return _number(value)
    if codec == "checkbox":
        if not isinstance(value, bool):
            raise ValueError("Expected True or False.")
        return value
    if codec == "date":
        return _date(value)
    if codec == "short":
        if value is None or value == "":
            return None
        if (
            not isinstance(value, str)
            or len(value) > _SHORT[kind]
            or sum(_units(char) for char in value) > _SHORT[kind]
        ):
            raise ValueError("Expected short text within the property limit.")
        return value
    if codec == "choice":
        if kind == "multi_select":
            return [_option(schema, name, item) for item in _items(value)]
        return None if value is None else _option(schema, name, value)
    if codec == "ids":
        items = _items(value)
        if not all(is_object_id(item) for item in items):
            raise ValueError("Expected a list of Notion IDs.")
        if kind == "people":
            return [{"object": "user", "id": item} for item in items]
        return [{"id": item} for item in items]
    if kind in _READ_ONLY:
        raise ValueError("Property is read-only.")
    raise ValueError("Unsupported property type.")


def _units(char: str) -> int:
    # Encoding malformed input would attach its contents to UnicodeEncodeError.
    if 0xD800 <= ord(char) <= 0xDFFF:
        raise ValueError("Invalid Unicode text.")
    return 2 if ord(char) > 0xFFFF else 1


def _items(value: object) -> list[Any]:
    if value is None:
        return []
    if (
        not isinstance(value, (list, tuple, set, frozenset))
        or len(value) > _ARRAY_LIMIT
    ):
        raise ValueError("Expected a collection of at most 100 items.")
    return (
        sorted(value, key=str) if isinstance(value, (set, frozenset)) else list(value)
    )


def _option(schema: Schema, name: str, value: object) -> dict[str, str]:
    if isinstance(value, str):
        option_id = schema._option_id(name, str.__str__(value))
        if option_id is not None:
            return {"id": option_id}
    raise ValueError("Expected an existing option name.")


def _text(value: object) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, str):
        raise ValueError("Expected text.")
    # Slice only at code point boundaries, counting astral characters twice.
    chunks = []
    start = units = 0
    for index, char in enumerate(value):
        size = _units(char)
        if units + size > 2000:
            chunks.append(value[start:index])
            if len(chunks) >= _ARRAY_LIMIT:
                raise ValueError("Text needs more than 100 chunks.")
            start, units = index, 0
        units += size
    if value:
        chunks.append(value[start:])
    return [{"type": "text", "text": {"content": chunk}} for chunk in chunks]


def _number(value: object) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Expected a finite decimal.")
        converted = float(value)
        if not math.isfinite(converted) or (converted == 0 and not value.is_zero()):
            raise ValueError("Decimal outside the supported range.")
        return int(value) if value == value.to_integral_value() else converted
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            if math.isfinite(value):
                return value
        except OverflowError:
            pass
    raise ValueError("Expected a finite number.")


def _date(value: object) -> dict[str, str | None] | None:
    if value is None:
        return None
    if isinstance(value, date):
        return {"start": value.isoformat(), "end": None}
    if not isinstance(value, DateRange):
        raise ValueError("Expected a date, datetime or DateRange.")
    start, end = value.start, value.end
    if (
        not isinstance(start, date)
        or not isinstance(end, date)
        or isinstance(start, datetime) != isinstance(end, datetime)
    ):
        raise ValueError("Expected two dates or two datetimes.")
    first, last = start, end
    if isinstance(start, datetime) and isinstance(end, datetime):
        if (start.utcoffset() is None) != (end.utcoffset() is None):
            raise ValueError("Inconsistent timezone awareness.")
        if start.utcoffset() is not None:
            # Comparing datetimes with the same tzinfo ignores the DST fold.
            first, last = start.astimezone(UTC), end.astimezone(UTC)
    if first > last:
        raise ValueError("Date range ends before it starts.")
    return {"start": start.isoformat(), "end": end.isoformat()}


def decode(properties: Mapping[str, Any]) -> dict[str, Any]:
    """Read plain values from page properties, leaving the raw page untouched."""
    if isinstance(properties, Mapping):
        try:
            return {name: _decode(prop) for name, prop in properties.items()}
        except (
            KeyError,
            TypeError,
            ValueError,
            OverflowError,
            OSError,
            ReadError,
            RecursionError,
        ):
            pass
    raise ValueError("Malformed or potentially incomplete page properties.")


def _string(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("Expected text.")
    return value


def _endpoint(value: str, zone: ZoneInfo | None) -> date:
    if len(value) <= 10:
        if zone is not None:
            raise ValueError("A named zone requires a time.")
        return date.fromisoformat(value)
    parsed = datetime.fromisoformat(value)
    if zone is None:
        return parsed
    wall = parsed.replace(tzinfo=None)
    matches = []
    for fold in (0, 1):
        candidate = wall.replace(tzinfo=zone, fold=fold)
        local = candidate.astimezone(UTC).astimezone(zone)
        # Gaps change the wall time; ordinary times round-trip only fold 0.
        if local.replace(tzinfo=None) != wall or local.fold != fold:
            continue
        if parsed.tzinfo is None or parsed.utcoffset() == local.utcoffset():
            matches.append(local)
    if len(matches) != 1:
        raise ValueError("Expected one matching local time.")
    return matches[0]


def _parse_date(value: dict[str, Any]) -> date | DateRange:
    key = value.get("time_zone")
    zone = None
    if key is not None:
        if not re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*", _string(key)):
            raise ValueError("Invalid zone key.")
        zone = ZoneInfo(key)
    start = _endpoint(value["start"], zone)
    if value.get("end") is None:
        return start
    span = DateRange(start, _endpoint(value["end"], zone))
    _date(span)  # Same range checks as for writing.
    return span


def _decode(prop: dict[str, Any]) -> object:
    if not isinstance(prop, dict):
        raise ValueError("Expected a property object.")
    check_request_status(prop)
    if (
        prop.get("has_more", False) is not False
        or prop.get("next_cursor") is not None
        or prop.get("next_url") is not None
        or prop.get("incomplete_reason") is not None
    ):
        raise ValueError("Incomplete property.")
    kind = _string(prop["type"])
    if kind in ("incomplete", "unsupported"):
        raise ValueError("Unavailable result.")
    value = prop[kind]
    if kind in ("title", "rich_text", "relation", "people", "multi_select", "array"):
        if not isinstance(value, list):
            raise ValueError("Expected an array.")
        # At the page preview boundary even a missing flag is ambiguous.
        if kind != "multi_select" and len(value) >= 25 and "has_more" not in prop:
            raise ValueError("Possibly truncated preview.")
        if kind == "array":
            return [_decode(item) for item in value]
        if kind in ("title", "rich_text"):
            return "".join(_string(item["plain_text"]) for item in value)
        if kind == "multi_select":
            return [_string(item["name"]) for item in value]
        if kind == "people" and any(
            not isinstance(item, dict)
            or item.get("object", "user") != "user"
            or item.get("type") == "group"
            for item in value
        ):
            raise ValueError("Only users can be represented by people IDs.")
        ids = [item["id"] for item in value]
        if not all(is_object_id(key) for key in ids):
            raise ValueError("Invalid page or user ID.")
        return ids
    if kind == "boolean" and value is None:
        return None
    if kind in ("checkbox", "boolean"):
        if not isinstance(value, bool):
            raise ValueError("Expected a boolean.")
        return value
    if kind in ("formula", "rollup"):
        return _decode(value)
    if kind in ("created_by", "last_edited_by"):
        user_id = value["id"]
        if not is_object_id(user_id):
            raise ValueError("Invalid audit user ID.")
        return user_id
    if kind in ("created_time", "last_edited_time"):
        stamp = datetime.fromisoformat(_string(value))
        if stamp.tzinfo is None or "T" not in value:
            raise ValueError("Expected an audit timestamp with offset.")
        return stamp
    if kind == "unique_id":
        number = value["number"]
        prefix = value.get("prefix")
        if prefix is not None:
            _string(prefix)
        if number is None:
            return None
        if type(number) is not int:
            raise ValueError("Expected a unique ID number.")
        return f"{prefix}-{number}" if prefix else number
    if value is None:
        return None
    if kind == "number":
        return _number(value)
    if kind in _SHORT or kind == "string":
        return _string(value)
    if kind in ("select", "status"):
        return _string(value["name"])
    if kind == "date":
        if not isinstance(value, dict):
            raise ValueError("Expected a date object.")
        return _parse_date(value)
    return deepcopy(value)
