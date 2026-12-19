"""Synchronous page creation. A create is never replayed."""

import contextlib
import json
from collections.abc import Mapping
from types import TracebackType
from typing import Any, Literal
from uuid import UUID

from notion_core import _checks, _failures, _reader, _responses
from notion_core._errors import Kind, ReadError

__all__ = ["WriteError", "Writer", "open_writer"]

_Outcome = Literal["not_sent", "rejected", "unknown"]


class WriteError(Exception):
    """A write failed. Check outcome before kind: unknown may mean created."""

    def __init__(
        self,
        kind: Kind | Literal["cleanup"],
        outcome: _Outcome,
        *,
        status: int | None = None,
        code: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(kind, outcome)
        self.kind = kind
        self.outcome = outcome
        self.status = status
        self.code = code
        self.retry_after = retry_after

    def __str__(self) -> str:
        if self.kind == "cleanup":
            return "Closing the writer failed. Do not repeat prior writes."
        return f"Notion page creation: {self.outcome} ({self.kind})."


def _failure(error: ReadError) -> WriteError:
    # The single-attempt classifier has already dropped provider text and
    # unrecognised codes. Even a rate limit on a 5xx cannot prove rejection.
    status = error.status
    rejected = status is not None and 400 <= status < 500 and status != 408
    kind = error.kind
    if error.code == "rate_limited" and kind != "blocked":
        kind = "limited"
    return WriteError(
        kind,
        "rejected" if rejected else "unknown",
        status=status,
        code=error.code,
        retry_after=error.retry_after,
    )


def _body(
    parent: Mapping[str, str], properties: Mapping[str, Any], token: str
) -> tuple[dict[str, str], dict[str, Any]]:
    if not isinstance(parent, Mapping) or not isinstance(properties, Mapping):
        raise ValueError
    target = dict(parent)
    (key,) = target
    if key not in ("page_id", "data_source_id"):
        raise ValueError
    _checks.object_id(target[key], key, token)
    values = dict(properties)
    if not all(
        isinstance(k, str) and k.strip() and isinstance(v, Mapping)
        for k, v in values.items()
    ):
        raise ValueError
    # Snapshot before pacing. Reject encoding failures and colliding keys
    # here, not inside the SDK where delivery could be ambiguous.
    encoded = json.dumps(values, ensure_ascii=False, allow_nan=False).encode()
    return target, json.loads(encoded, object_pairs_hook=_checks._unique_keys)


def _page(result: object, parent: dict[str, str], token: str) -> dict[str, Any]:
    page = _responses.single(result, "page")
    _checks.object_id(page.get("id"), "id", token)
    if "parent" in page:
        actual = page["parent"]
        (key,) = parent
        other = "data_source_id" if key == "page_id" else "page_id"
        if (
            not isinstance(actual, dict)
            or actual.get("type", key) != key
            or other in actual
        ):
            raise ValueError
        # UUID alone accepts braces, URNs and misplaced dashes.
        returned = _checks.object_id(actual.get(key), key, token)
        if "database_id" in actual:
            _checks.object_id(actual["database_id"], "database_id", token)
        if UUID(returned) != UUID(parent[key]):
            raise ValueError
    return page


class Writer:
    """One page-creation session per thread. Use open_writer() to create it."""

    def __init__(
        self,
        *,
        token: str,
        notion_version: str = "2025-09-03",
        timeout_seconds: float = 30.0,
        min_interval_seconds: float = 0.0,
    ) -> None:
        # Compose rather than inherit: share setup, pacing, one SDK and
        # cleanup without exposing reads or entering the read retry loop.
        try:
            self._session = _reader.open_reader(
                token=token,
                notion_version=notion_version,
                timeout_seconds=timeout_seconds,
                min_interval_seconds=min_interval_seconds,
            )
        except ReadError as exc:
            failure = WriteError(exc.kind, "not_sent")
        else:
            return
        raise failure

    def _ensure_open(self) -> None:
        if self._session._closed:
            raise WriteError("closed", "not_sent")

    def __enter__(self) -> "Writer":
        self._ensure_open()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if exc_type is None:
            self.close()
        else:
            with contextlib.suppress(WriteError):
                self.close()

    def close(self) -> None:
        """Close once. A cleanup failure says nothing about prior writes."""
        try:
            self._session.close()
        except ReadError:
            pass
        else:
            return
        raise WriteError("cleanup", "unknown")

    def create_page(
        self, *, parent: Mapping[str, str], raw_properties: Mapping[str, Any]
    ) -> dict[str, Any]:
        """POST once to create a page and return its raw Notion JSON object."""
        session = self._session
        self._ensure_open()
        try:
            target, properties = _body(parent, raw_properties, session._token)
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:
            return self._create(target, properties)
        # Raise outside handlers: exception context can contain caller data.
        raise failure

    def _create(
        self, parent: dict[str, str], properties: dict[str, Any]
    ) -> dict[str, Any]:
        session = self._session
        outcome: _Outcome = "not_sent"
        try:
            session._pace()
            outcome = "unknown"
            result = session._attempt(
                lambda: session._sdk.pages.create(parent=parent, properties=properties)
            )
        except Exception:
            # A clock failure after sending cannot establish non-delivery.
            failure = WriteError("fatal", outcome)
        else:
            if isinstance(result, _failures.Failure):
                raise _failure(result.error)
            try:
                return _page(result, parent, session._token)
            except (ReadError, ValueError):
                failure = WriteError("malformed", "unknown")
        raise failure


def open_writer(
    *,
    token: str,
    notion_version: str = "2025-09-03",
    timeout_seconds: float = 30.0,
    min_interval_seconds: float = 0.0,
) -> Writer:
    """Open a writer without making a request. No redirects, proxies or retries."""
    return Writer(
        token=token,
        notion_version=notion_version,
        timeout_seconds=timeout_seconds,
        min_interval_seconds=min_interval_seconds,
    )
