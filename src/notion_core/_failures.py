"""Turn an SDK or transport failure into a `ReadError`.

Only the HTTP status, Notion's error code, the rate-limit reason and the
Retry-After header are read from a failed response. Notion's message text is
never copied: it can quote the request, and in error bodies it is free text
this package cannot vouch for.
"""

import json
import math
import re
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, NamedTuple

import httpx
from notion_client.errors import HTTPResponseError, RequestTimeoutError

from notion_core._errors import Kind, ReadError

# Notion uses this as an error code and as a rate-limit reason. Either way it
# means the integration is blocked: waiting and retrying will not help.
BLOCKED = "public_api_request_blocked"

# The error codes Notion documents. Only these are copied into a ReadError:
# anything else in "code" is provider-controlled text, possibly a credential
# echoed back, and is dropped. Classification falls back to the status.
CODES = frozenset(
    {
        "invalid_json",
        "invalid_request_url",
        "invalid_request",
        "invalid_grant",
        "validation_error",
        "missing_version",
        "unauthorized",
        "restricted_resource",
        "object_not_found",
        "conflict_error",
        "rate_limited",
        "internal_server_error",
        "bad_gateway",
        "service_unavailable",
        "database_connection_unavailable",
        "gateway_timeout",
        BLOCKED,
    }
)

# Failures on the way to Notion or back, where trying again can help; a body
# that cannot be decompressed is an unusable answer, like one that is not
# JSON. Other httpx errors (a local protocol error, an unsupported scheme, a
# proxy error) come from this side and are fatal. The SDK turns every httpx
# timeout into RequestTimeoutError.
_REMOTE_FAILURES = (
    httpx.TimeoutException,
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.RemoteProtocolError,
    httpx.DecodingError,
)

# Retry-After as seconds, in ASCII digits. HTTP allows whole seconds only;
# decimals are accepted too. Signs, exponents and "inf" are not numbers here.
_SECONDS = re.compile(r"[0-9]+(?:\.[0-9]+)?")

_TEXT: dict[Kind, str] = {
    "blocked": "Notion is blocking API requests from this integration",
    "limited": "Notion is rate limiting requests",
    "denied": "Notion refused the token, or the integration lacks access",
    "missing": "Notion found no such object, or it is not shared with the integration",
    "invalid": "Notion rejected the request as invalid",
    "transient": "Notion could not answer the request",
    "fatal": "Notion answered with an error this package does not handle",
}


class Failure(NamedTuple):
    """A failed attempt: the error to raise, and how long Notion asked to wait.

    `wait` is the Retry-After in seconds, `math.inf` when Notion sent one too
    large to represent, or None when there was none or it was unreadable.
    """

    error: ReadError
    wait: float | None


def classify(error: Exception, now: Callable[[], datetime], token: str) -> Failure:
    """The `Failure` for an exception raised while sending one request."""
    if isinstance(error, HTTPResponseError):
        return _from_response(error.status, error.body, error.headers, now, token)
    if isinstance(error, RequestTimeoutError):
        return Failure(ReadError("transient", "Timed out waiting for Notion."), None)
    if isinstance(error, _REMOTE_FAILURES):
        message = f"The connection to Notion failed ({type(error).__name__})."
        return Failure(ReadError("transient", message), None)
    if isinstance(error, json.JSONDecodeError | UnicodeDecodeError):
        # A 2xx answer whose body is not JSON, such as a proxy's error page.
        return Failure(
            ReadError("transient", "Notion's answer was not valid JSON."), None
        )
    message = f"Unexpected {type(error).__name__} while reading from Notion."
    return Failure(ReadError("fatal", message), None)


def _from_response(
    status: int,
    body: str,
    headers: httpx.Headers,
    now: Callable[[], datetime],
    token: str,
) -> Failure:
    payload = _json_object(body)
    code = payload.get("code")
    code = code if isinstance(code, str) and code in CODES else None
    additional = payload.get("additional_data")
    reason = (
        additional.get("rate_limit_reason") if isinstance(additional, dict) else None
    )
    kind = _kind(status, code, blocked=BLOCKED in (code, reason))
    # A token that happens to equal a documented code still classified the
    # error above, but is never copied into it.
    shown = None if code == token else code
    detail = f"status {status}, code {shown}" if shown else f"status {status}"
    wait = retry_after_seconds(headers.get("retry-after"), now)
    error = ReadError(
        kind,
        f"{_TEXT[kind]} ({detail}).",
        status=status,
        code=shown,
        retry_after=wait if wait is not None and math.isfinite(wait) else None,
    )
    return Failure(error, wait)


def _kind(status: int, code: str | None, *, blocked: bool) -> Kind:
    # The order matters: a blocked integration can be answered with 429,
    # and 529 is a 5xx that means "slow down", not "try again".
    if blocked:
        return "blocked"
    if status in (429, 529):
        return "limited"
    if status in (401, 403):
        return "denied"
    if status == 404:
        return "missing"
    if status == 400 and code == "validation_error":
        return "invalid"
    if status == 409 or 500 <= status < 600:
        return "transient"
    return "fatal"


def _json_object(text: str) -> dict[str, Any]:
    try:
        payload = json.loads(text)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def retry_after_seconds(value: str | None, now: Callable[[], datetime]) -> float | None:
    """Seconds to wait from a Retry-After header.

    None if there is no header or it is neither a number of seconds nor an
    HTTP date. `math.inf` if it is a number too large for a float.
    """
    if value is None:
        return None
    value = value.strip()
    if _SECONDS.fullmatch(value):
        # A long run of digits parses to infinity.
        return float(value)
    # Besides ValueError, the parser raises OverflowError or TypeError on
    # some Python versions for a field too large, such as a 24-digit year.
    try:
        when = parsedate_to_datetime(value)
    except (ValueError, OverflowError, TypeError):
        return None
    # "-0000" means UTC with no zone information; it parses as naive.
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - now()).total_seconds())
