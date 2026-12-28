"""Writes that shape a workspace: databases, data source schemas and views.

A base class of `Writer`; see that class for the session and send loop.
"""

from collections.abc import Callable, Mapping
from typing import Any
from uuid import UUID

from notion_core import (
    _checks,
    _provisioning,
    _reader,
    _resource_receipts,
    _responses,
    _schema_updates,
)
from notion_core import _write_payloads as _payloads
from notion_core._errors import ReadError
from notion_core._write_errors import WriteError
from notion_core.schema import Schema as _Schema


class StructureWrites:
    """Database, schema and view writes of a `Writer`."""

    _session: _reader.Reader

    def _ensure_open(self) -> None:
        raise NotImplementedError("Writer defines _ensure_open.")

    def _write(
        self,
        send: Callable[[], object],
        receipt: Callable[[object], dict[str, Any]],
        *,
        before_send: Callable[[], None] | None = None,
        attachments: set[str] | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError("Writer defines _write.")

    def create_database(
        self, *, parent_page_id: str, title: str, initial_data_source: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Create one database with its initial source; never amend a schema."""
        self._ensure_open()
        session = self._session
        try:
            target = _checks.object_id(parent_page_id, "parent_page_id", session._token)
            body = _provisioning.database(
                target, title, initial_data_source, session._token
            )
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:
            return self._write(
                lambda: session._sdk.databases.create(**body),
                lambda result: _resource_receipts.database_created(
                    result, session._token, target
                ),
            )
        raise failure

    # Set only for a bulk schema operation. A direct call retains its usual
    # error mapping and readback behavior.
    _schema_guard: Callable[[dict[str, Any] | ReadError, bool], None] | None = None

    def _schema_read(self, target: str, *, final: bool) -> _Schema:
        try:
            schema = self._session.get_schema(target)
        except ReadError as exc:
            if self._schema_guard is not None:
                self._schema_guard(exc, final)
            raise
        if self._schema_guard is not None:
            self._schema_guard(schema.raw, final)
        return schema

    def update_schema(
        self,
        data_source_id: str,
        *,
        expected: _Schema,
        additions: Mapping[str, Any],
        updates: Mapping[str, Any],
        related: _Schema | None = None,
    ) -> _Schema:
        """Check a snapshot, PATCH once, and return a verified fresh snapshot."""
        self._ensure_open()
        session = self._session
        try:
            target = _checks.object_id(data_source_id, "data_source_id", session._token)
            plan = _schema_updates.Plan(
                target, expected, additions, updates, session._token, related
            )
            plan.check(self._schema_read(target, final=False), before=True)
            if plan.related is not None:
                plan.related.check(self._schema_read(plan.related.target, final=False))
        except ReadError as exc:
            failure = WriteError(exc.kind, "not_sent")
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:

            def receipt(result: object) -> dict[str, Any]:
                raw = _responses.single(result, "data_source")
                if self._schema_guard is not None:
                    self._schema_guard(raw, False)
                confirmed = plan.check(_Schema(raw))
                primary = plan.readback(
                    confirmed, self._schema_read(target, final=True)
                )
                if plan.related is not None:
                    plan.related.check(
                        self._schema_read(plan.related.target, final=True), primary
                    )
                return primary

            return _Schema(
                self._write(
                    lambda: session._sdk.data_sources.update(
                        target, properties=plan.properties
                    ),
                    receipt,
                )
            )
        raise failure

    def create_view(
        self, *, database_id: str, data_source_id: str, raw_view: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Create a normal view, requiring a receipt scoped to both IDs."""
        self._ensure_open()
        session = self._session
        try:
            database = _checks.object_id(database_id, "database_id", session._token)
            source = _checks.object_id(data_source_id, "data_source_id", session._token)
            if UUID(database) == UUID(source):
                raise ValueError
            body = _provisioning.view(raw_view, session._token, creating=True)
            body.update(database_id=database, data_source_id=source)
            _payloads.check_size(body)
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:
            return self._write(
                lambda: session._sdk.views.create(**body),
                lambda result: _resource_receipts.view(
                    result,
                    session._token,
                    database_id=database,
                    data_source_id=source,
                    layout=body["type"],
                    writing=True,
                ),
            )
        raise failure

    def create_linked_view(
        self,
        *,
        parent_page_id: str,
        data_source_id: str,
        raw_view: Mapping[str, Any],
        after_block_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a linked database and view on a page in one POST, without reads."""
        self._ensure_open()
        session = self._session
        try:
            body, reserved = _provisioning.linked_view(
                parent_page_id, data_source_id, raw_view, after_block_id, session._token
            )
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:
            return self._write(
                lambda: session._sdk.views.create(**body),
                lambda result: _resource_receipts.view(
                    result,
                    session._token,
                    data_source_id=body["data_source_id"],
                    layout=body["type"],
                    writing=True,
                    reserved=reserved,
                ),
            )
        raise failure

    def update_view(
        self, view_id: str, *, raw_changes: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Patch explicit settings once, without retrieving or merging the view."""
        self._ensure_open()
        session = self._session
        try:
            target = _checks.object_id(view_id, "view_id", session._token)
            body = _provisioning.view(raw_changes, session._token, creating=False)
            _payloads.check_size(body)
        except Exception:
            failure = WriteError("invalid", "not_sent")
        else:
            return self._write(
                lambda: session._sdk.views.update(target, **body),
                lambda result: _resource_receipts.view(
                    result,
                    session._token,
                    target=target,
                    layout=body.get("configuration", {}).get("type"),
                    writing=True,
                ),
            )
        raise failure
