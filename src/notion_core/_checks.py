"""Checks on caller input, made before anything is built or sent.

Messages name the argument and never echo its value: a token passed in the
wrong place must not end up in an exception. Each failure is raised outside
any exception handler, so it chains to nothing that could quote the value.
"""

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any, TypeGuard
from urllib.parse import unquote

from notion_core._errors import ReadError

# Notion object IDs are UUIDs, written with or without dashes, in ASCII hex.
# Anything else (braces, "urn:uuid:", path characters) is refused, so an ID
# can never add a segment or a query to the request path.
_OBJECT_ID = re.compile(
    r"[0-9a-fA-F]{32}"
    r"|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

# Property IDs are opaque, and Notion hands them out already percent-encoded
# ("%3AUPa"). They go into the request path exactly as given, so only
# characters httpx leaves untouched in a path are allowed, plus complete %XX
# escapes: a raw "/", "?" or "#" would change the path or start a query.
_PROPERTY_ID = re.compile(r"(?:[A-Za-z0-9\-._~!$&'()*+,;=:@]|%[0-9A-Fa-f]{2})+")

# The shape of a date, in ASCII digits: it becomes an HTTP header. It is not
# checked as a calendar date; Notion rejects versions it does not know.
_NOTION_VERSION = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

# Printable ASCII without spaces: the token goes into an HTTP header.
_TOKEN = re.compile(r"[\x21-\x7e]+")

# The longest timeout or interval accepted, in seconds. A bound keeps every
# value representable for the clock and socket calls it ends up in.
MAX_SECONDS = 86_400


def invalid(message: str) -> ReadError:
    return ReadError("invalid", message)


def holds_token(value: str, token: str) -> bool:
    """Whether `value` carries `token`, as given or after one decoding pass.

    Applied to object IDs, property IDs and Notion's cursors, which go into
    request lines that httpx logs. Query filters and sorts are application
    data and are not inspected. The decoded text is only compared, never sent.
    """
    return token in value or token in unquote(value)


def is_object_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(_OBJECT_ID.fullmatch(value))


def object_id(value: object, name: str, token: str) -> str:
    if not is_object_id(value):
        raise invalid(f"{name} must be a Notion ID: 32 hex digits, dashes optional.")
    # Keep the matched spelling, not subclass hooks used by UUID or SDK paths.
    value = str.__str__(value)
    if holds_token(value, token):
        raise invalid(f"{name} must not contain the token.")
    return value


def property_id(value: object, token: str | None) -> str:
    if not isinstance(value, str) or not _PROPERTY_ID.fullmatch(value):
        raise invalid(
            "property_id must be a property ID as Notion returns it, "
            "percent-encoded where needed."
        )
    value = str.__str__(value)
    if token is not None and holds_token(value, token):
        raise invalid("property_id must not contain the token.")
    decoded = unquote(value)
    # "." and ".." are dot segments, which URL handling collapses into the
    # parent path; the SDK refuses ".." too. Checked after one decoding pass.
    if decoded == "." or ".." in decoded:
        raise invalid("property_id must not be a dot segment or contain '..'.")
    return value


def page_size(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100:
        raise invalid("page_size must be an integer from 1 to 100.")
    return value


class _CollidingKeys(ValueError):
    pass


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # json.dumps converts keys such as 1 and "1" to the same string and writes
    # both, so the body sent would hold a duplicate key while a plain decode
    # keeps only the last value. Refused, so what is sent is what is kept.
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _CollidingKeys
    return result


def query_body(filter: object, sorts: object) -> dict[str, Any]:
    """The JSON body of a data source query, holding only what was given.

    It is an independent copy, taken now: the caller may change its own
    objects while the query is being paged through, and every page must send
    the query the first page was asked with. The values are encoded as
    httpx will send them, so values that cannot be encoded as JSON fail
    here as `invalid`, before the first request. Exceptions raised by custom
    containers while their contents are being read may propagate unchanged.
    Keys that are not strings are converted as
    `json.dumps` converts them (`1` becomes `"1"`); a mapping whose keys
    collide once converted (`1` and `"1"`) is refused.
    """
    if filter is not None and not isinstance(filter, Mapping):
        raise invalid("filter must be a mapping or None.")
    if sorts is not None and (
        isinstance(sorts, str | bytes | Mapping)
        or not isinstance(sorts, Sequence)
        or not all(isinstance(sort, Mapping) for sort in sorts)
    ):
        raise invalid("sorts must be a list of mappings or None.")
    problem: str | None = None
    try:
        # Copying a mapping runs the caller's code, which can fail with a
        # message quoting the caller's data: it is inside the handler too.
        body: dict[str, Any] = {}
        if filter is not None:
            body["filter"] = dict(filter)
        if sorts is not None:
            body["sorts"] = [dict(sort) for sort in sorts]
        encoded = json.dumps(
            body, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
        snapshot: dict[str, Any] = json.loads(encoded, object_pairs_hook=_unique_keys)
    except _CollidingKeys:
        problem = (
            "filter and sorts must not hold keys that collide once converted "
            "to JSON strings, such as 1 and '1'."
        )
    except (TypeError, ValueError, RecursionError):
        problem = (
            "filter and sorts must be JSON-compatible: dicts, lists, strings, "
            "finite numbers, booleans and None."
        )
    # Raised outside the handler: the encoder's message can quote the value.
    if problem is not None:
        raise invalid(problem)
    return snapshot


def token(value: object) -> str:
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise invalid("token must be a non-empty string of printable ASCII.")
    return str.__str__(value)


def notion_version(value: object) -> str:
    if not isinstance(value, str) or not _NOTION_VERSION.fullmatch(value):
        raise invalid("notion_version must be a date such as '2025-09-03'.")
    return str.__str__(value)


def _seconds(value: object, *, low: float, allow_low: bool) -> float | None:
    # Comparisons between Python numbers are exact, so a huge int is simply
    # too large here rather than overflowing; NaN fails every comparison.
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    above_low = value >= low if allow_low else value > low
    if not above_low or not value <= MAX_SECONDS:
        return None
    return float(value)


def timeout_seconds(value: object) -> float:
    number = _seconds(value, low=0, allow_low=False)
    if number is None:
        raise invalid(
            f"timeout_seconds must be a number above 0, at most {MAX_SECONDS}."
        )
    return number


def max_attempts(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise invalid("max_attempts must be an integer of at least 1.")
    return value


def min_interval_seconds(value: object) -> float:
    number = _seconds(value, low=0, allow_low=True)
    if number is None:
        raise invalid(f"min_interval_seconds must be a number from 0 to {MAX_SECONDS}.")
    return number


def trust_env(value: object) -> bool:
    if not isinstance(value, bool):
        raise invalid("trust_env must be True or False.")
    return value
