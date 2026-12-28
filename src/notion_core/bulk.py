"""Bounded, single-use writes with caller-owned checkpoints."""

import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal, Self, TypeAlias, get_args
from uuid import UUID

import httpx

from notion_core import ReadError, _checks, _failures, _responses
from notion_core import _bulk_operations as _ops
from notion_core._bulk_operations import (
    AppendChildren,
    Create,
    CreateLinkedView,
    CreateView,
    Update,
    UpdateBlock,
    UpdateSchema,
    UpdateView,
)
from notion_core.writes import WriteError, Writer

__all__ = [
    "AppendChildren",
    "Batch",
    "Create",
    "CreateLinkedView",
    "CreateView",
    "Operation",
    "Report",
    "Result",
    "Update",
    "UpdateBlock",
    "UpdateSchema",
    "UpdateView",
    "prepare",
]

# Any one item `prepare()` accepts.
Operation: TypeAlias = _ops.Item


@dataclass(frozen=True, slots=True)
class Result:
    """What happened to one prepared item, keyed by the caller's `key`.

    Check `outcome` first: `unknown` means the write may have happened.
    The ID fields hold what the item created or changed, when known.
    """

    key: str
    outcome: Literal["in_flight", "not_sent", "success", "rejected", "unknown"]
    page_id: str | None = None
    kind: str | None = None
    status: int | None = None
    code: str | None = None
    retry_after: float | None = None
    verification: Literal["passed", "failed"] | None = None
    block_ids: tuple[str, ...] = ()
    view_id: str | None = None
    database_id: str | None = None
    data_source_id: str | None = None
    backpressure: bool = False


_Stop = Literal["checkpoint", "verification", "unknown", "limited", "failed"]
_Hook = Callable[[Result], bool]


@dataclass(frozen=True, slots=True)
class Report:
    """The results of one run, in order, and why it stopped early, if it did."""

    results: tuple[Result, ...]
    stop_reason: _Stop | None


def _snapshot(
    items: Iterable[_ops.Item], ids: _ops.Identities, version: str
) -> tuple[_ops.Item, ...]:
    steps: list[_ops.Item] = []
    keys: set[str] = set()
    for item in items:
        if len(steps) == 100 or type(item) not in get_args(_ops.Item):
            raise ValueError
        key = item.key
        if (
            type(key) is not str
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", key)
            or key in keys
            or _checks.holds_token(key, ids.token)
        ):
            raise ValueError
        keys.add(key)
        steps.append(_ops.detach(item, ids, version))
    if not steps:
        raise ValueError
    return tuple(steps)


def prepare(writer: Writer, items: Iterable[Operation]) -> "Batch":
    """Validate and detach the whole plan before permitting any request."""
    return Batch(writer, items)


# The least time between a batch's requests: Notion's documented average
# rate limit is three requests a second.
_INTERVAL_SECONDS = 1 / 3


def _plan(
    writer: Writer, items: Iterable[_ops.Item]
) -> tuple[tuple[_ops.Item, ...], "_Identities", Writer]:
    try:
        if not isinstance(writer, Writer):
            raise ValueError
        ids = _Identities(writer._session._token)
        steps = _snapshot(items, ids, writer._session._settings.notion_version)
        writer._ensure_open()
        paced = _paced(writer)
    except Exception:
        failure = WriteError("invalid", "not_sent")
    else:
        return steps, ids, paced
    raise failure


def _paced(writer: Writer) -> Writer:
    """`writer`, or a view of its session spacing requests by the batch minimum."""
    session = writer._session
    if session._settings.min_interval_seconds >= _INTERVAL_SECONDS:
        return writer
    view = Writer.__new__(Writer)
    view._session = session._sibling(
        max_attempts=session._settings.max_attempts,
        min_interval_seconds=_INTERVAL_SECONDS,
    )
    return view


class _Identities(_ops.Identities):
    def page(self, page: dict[str, Any], step: Create | Update) -> str:
        token = self.token
        _ops.completion(page)
        uid = self.reserve(page["id"], "page_id", new=isinstance(step, Create))
        identity = UUID(uid)
        if "page_id" in page:
            _responses.identity(page["page_id"], token, uid)
        if isinstance(step, Create) and "parent" not in page:
            raise ValueError
        if {"block_id", "parent_id", "view_id"} & page.keys():
            raise ValueError  # Ambiguous alternative page or parent identity.
        parent = page.get("parent", {})
        if "parent" in page:
            if not isinstance(parent, dict):
                raise ValueError
            _ops.completion(parent)
            fields = set(parent) - {
                "type",
                "request_status",
                "has_more",
                "next_cursor",
                "next_url",
                "incomplete_reason",
                "partial",
                "is_partial",
                "incomplete",
                "is_incomplete",
            }
            if "data_source_id" in fields:
                fields.discard("database_id")
            (kind,) = fields
            if parent.get("type", kind) != kind:
                raise ValueError
            if kind in ("workspace", "page_id", "block_id") and (
                "data_source_id" in page or "database_id" in page
            ):
                raise ValueError
            if kind == "workspace":
                if parent[kind] is not True:
                    raise ValueError
            elif kind not in ("page_id", "block_id", "data_source_id", "database_id"):
                raise ValueError
        ids: dict[str, str] = {}
        for name in ("page_id", "block_id", "data_source_id", "database_id"):
            if name in parent:
                ids[name] = self.reserve(parent[name], name)
            if name in page and name != "page_id":
                _responses.identity(page[name], token, parent.get(name))
                ids[name] = self.reserve(page[name], name)
        if any(UUID(other) == identity for other in ids.values()):
            raise ValueError
        if "data_source_id" in ids and "database_id" in ids:
            self.owner(ids["data_source_id"], ids["database_id"])
        return uid

    def block(self, block: dict[str, Any], *, new: bool) -> str:
        _ops.completion(block)
        if {
            "page_id",
            "parent_id",
            "view_id",
            "database_id",
            "data_source_id",
        } & block.keys():
            raise ValueError
        uid = self.reserve(block["id"], "block_id", new=new)
        if "block_id" in block:
            _responses.identity(block["block_id"], self.token, uid)
        if "parent" in block:
            role = block["parent"]["type"]
            if role not in ("block_id", "page_id"):
                raise ValueError
            # A top-level block_id echoes the block, not its parent.
            if _responses.parent_uuid(
                {"parent": block["parent"]}, role, self.token, None
            ) == UUID(uid):
                raise ValueError
            self.reserve(block["parent"][role], role)
        return uid

    def view(
        self, view: dict[str, Any], step: CreateView | CreateLinkedView | UpdateView
    ) -> Result:
        _ops.completion(view)
        if {"page_id", "block_id", "parent_id"} & view.keys():
            raise ValueError
        uid = self.reserve(view["id"], "view_id", new=not isinstance(step, UpdateView))
        database = self.reserve(
            view["parent"]["database_id"],
            "database_id",
            new=isinstance(step, CreateLinkedView),
        )
        source = self.reserve(view["data_source_id"], "data_source_id")
        return Result(
            step.key,
            "success",
            view_id=uid,
            database_id=database,
            data_source_id=source,
        )


def _initial(step: _ops.Item) -> Result:
    result = Result(step.key, "not_sent")
    if isinstance(step, Update):
        return replace(result, page_id=step.page_id)
    if isinstance(step, UpdateBlock):
        return replace(result, block_ids=(step.block_id,))
    if isinstance(step, UpdateView):
        return replace(result, view_id=step.view_id)
    if isinstance(step, UpdateSchema):
        return replace(result, data_source_id=step.data_source_id)
    return result


def _dispatch(writer: Writer, step: _ops.Item, reserved: _Identities) -> Result:
    if isinstance(step, Create):
        page = writer.create_page(
            parent=step.parent,
            raw_properties=step.raw_properties,
            children=step.children,
        )
        return Result(step.key, "success", reserved.page(page, step))
    if isinstance(step, Update):
        page = writer.update_page_properties(
            step.page_id, raw_properties=step.raw_properties
        )
        return Result(step.key, "success", reserved.page(page, step))
    if isinstance(step, AppendChildren):
        receipt = writer.append_children(
            step.parent_id, children=step.children, after=step.after
        )
        _ops.completion(receipt)
        if {
            "id",
            "parent",
            "parent_id",
            "page_id",
            "block_id",
            "view_id",
            "database_id",
            "data_source_id",
        } & receipt.keys():
            raise ValueError
        blocks = tuple(reserved.block(b, new=True) for b in receipt["results"])
        return Result(step.key, "success", block_ids=blocks)
    if isinstance(step, UpdateBlock):
        block = writer.update_block(step.block_id, raw_block=step.raw_block)
        return Result(
            step.key, "success", block_ids=(reserved.block(block, new=False),)
        )
    if isinstance(step, UpdateSchema):
        schema = writer.update_schema(
            step.data_source_id,
            expected=step.expected,
            additions=step.additions,
            updates=step.updates,
        )
        return Result(
            step.key,
            "success",
            data_source_id=schema.source_id,
            database_id=schema.raw["parent"]["database_id"],
        )
    if isinstance(step, CreateView):
        view = writer.create_view(
            database_id=step.database_id,
            data_source_id=step.data_source_id,
            raw_view=step.raw_view,
        )
    elif isinstance(step, CreateLinkedView):
        view = writer.create_linked_view(
            parent_page_id=step.parent_page_id,
            data_source_id=step.data_source_id,
            raw_view=step.raw_view,
            after_block_id=step.after_block_id,
        )
    else:
        view = writer.update_view(step.view_id, raw_changes=step.raw_changes)
    return reserved.view(view, step)


class _Watch:
    """What one operation's requests showed: backpressure and read failures.

    Writer intentionally drops unusable delays and successful headers, so
    the operation is observed here instead; the header text is never exposed.
    """

    def __init__(self, token: str) -> None:
        self._token = token
        self.header: str | None = None
        self.limited = False
        self.read_error: ReadError | None = None

    def response(self, response: httpx.Response) -> None:
        self.header = response.headers.get("retry-after")
        self.limited = (
            self.limited
            or self.header is not None
            or response.status_code in (429, 529)
        )

    def rate_limited(self) -> None:
        self.limited = True

    def schema(self, value: dict[str, Any] | ReadError, final: bool) -> None:
        if isinstance(value, ReadError):
            self.read_error = value
            self.limited = (
                self.limited or value.kind == "limited" or value.code == "rate_limited"
            )
            return
        if self.limited and not final:
            raise ReadError("limited", "Backpressure during schema update.")
        _ops.schema_identity(value, self._token)


def _attempt(
    writer: Writer, step: _ops.Item, reserved: _Identities
) -> tuple[Result, _Stop | None]:
    session = writer._session
    hooks = session._http.event_hooks["response"]
    watch = _Watch(session._token)
    previous = writer._schema_guard
    previous_limit = session._on_rate_limit
    try:
        hooks.append(watch.response)
        session._on_rate_limit = watch.rate_limited
        if isinstance(step, UpdateSchema):
            writer._schema_guard = watch.schema
        result = _dispatch(writer, step, reserved)
    except WriteError as exc:
        detail = watch.read_error or exc
        result = replace(
            _initial(step),
            outcome=exc.outcome,
            kind=exc.kind,
            status=detail.status,
            code=detail.code,
            retry_after=detail.retry_after,
        )
    except (ReadError, ValueError, KeyError, TypeError):
        result = replace(_initial(step), outcome="unknown", kind="malformed")
    except Exception:
        result = replace(_initial(step), outcome="unknown", kind="fatal")
    finally:
        session._on_rate_limit = previous_limit
        writer._schema_guard = previous
        hooks.remove(watch.response)
    return _settle(result, watch.header, watch.limited, session._runtime.now)


def _settle(
    result: Result, header: str | None, limited: bool, now: Callable[[], datetime]
) -> tuple[Result, _Stop | None]:
    """Add backpressure to one attempt's result and decide whether to stop."""
    if header is not None and result.retry_after is None:
        try:
            delay = _failures.retry_after_seconds(header, now)
        except Exception:
            delay = None  # Even an unreadable delay stops the batch.
        if delay is not None and math.isfinite(delay):
            result = replace(result, retry_after=delay)
    if (
        limited
        or result.kind == "limited"
        or result.code == "rate_limited"
        or result.status in (429, 529)
        or result.retry_after is not None
    ):
        result = replace(result, backpressure=True)
    if result.outcome == "unknown":
        return result, "unknown"
    if result.backpressure:
        return result, "limited"
    if result.outcome == "success" or (
        result.outcome == "rejected"
        and result.status == 400
        and result.kind == "invalid"
        and result.code == "validation_error"
    ):
        return result, None
    return result, "failed"


def _ack(hook: _Hook, result: Result) -> bool:
    try:
        return hook(result) is True
    except Exception:
        return False


class Batch:
    """Single-threaded. Obtain via prepare; copies share the one run."""

    __slots__ = ("__ids", "__steps", "__used", "__writer")

    def __init__(self, writer: Writer, items: Iterable[Operation]) -> None:
        if hasattr(self, "_Batch__used"):
            raise WriteError("invalid", "not_sent")
        self.__steps, self.__ids, self.__writer = _plan(writer, items)
        self.__used = False

    def __copy__(self) -> Self:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        return self

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(step.key for step in self.__steps)

    def run(self, *, checkpoint: _Hook, verify: _Hook | None = None) -> Report:
        """Consume once, even on interruption. No automatic retry or recovery."""
        if self.__used:
            raise WriteError("invalid", "not_sent")
        self.__used = True
        if not callable(checkpoint) or (verify is not None and not callable(verify)):
            raise WriteError("invalid", "not_sent")
        reserved = self.__ids
        results = [_initial(s) for s in self.__steps]
        stop: _Stop | None = None
        for index, step in enumerate(self.__steps):
            if not _ack(checkpoint, replace(results[index], outcome="in_flight")):
                stop = "checkpoint"
                break
            result, stop = _attempt(self.__writer, step, reserved)
            results[index] = result
            if not _ack(checkpoint, result):
                stop = "checkpoint"
                break
            if result.outcome == "success" and verify is not None and stop is None:
                passed = _ack(verify, result)
                results[index] = replace(
                    result, verification="passed" if passed else "failed"
                )
                if not _ack(checkpoint, results[index]):
                    stop = "checkpoint"
                elif not passed:
                    stop = "verification"
            if stop is not None:
                break
        return Report(tuple(results), stop)
