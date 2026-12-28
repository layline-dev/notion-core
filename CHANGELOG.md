# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.3.0] - 2026-12-28

### Added

- Optional `notion_core.bulk` prepares up to 100 independent page, block,
  schema and view operations offline. It runs them once with caller-owned
  checkpoints, reports resource IDs and stops on backpressure, including
  between the requests of a verified schema update. A batch spaces its
  requests at least a third of a second apart, whatever the writer's own
  `min_interval_seconds`.
- `Reader.query_pages()` and `Reader.get_page()` accept `filter_properties`
  to request and check specific page properties by exact name or ID.
- `Writer.update_schema()` checks a snapshot before one targeted PATCH for
  rich text, reciprocal self-relations or Status options and verifies a fresh
  readback. It can also add plain number and ordered select properties,
  verifying the format, option names and assigned IDs on readback, and
  formulas with exact expression checks. With a `Schema` of a second data
  source passed as `related`, it can add a new reciprocal relation or a sum
  rollup across data sources, checking both sources before and after the
  single PATCH.
- `Writer.create_linked_view()` creates a linked database and view of an
  existing source on a page, optionally after a specified block, in one POST.
- `open_reader()` and `open_writer()` accept `on_request`, called with a
  `RequestEvent` after every attempt: endpoint family, method, status,
  duration, attempt number, whether it was rate limited and `Retry-After`.
  An attempt is one SDK call, normally one HTTP request. Events carry no
  URL, ID, body, header or token. An exception the callback raises is
  dropped and counted, and never changes the request's outcome.
- `Reader.counters` and `Writer.counters` return a `RequestCounters`
  snapshot: attempts, successes, failures by kind, rate-limited attempts,
  refused requests, seconds waited and callback errors.
- `request_budget` caps the attempts a session makes. A read past it raises
  `ReadError` (`fatal`); a write raises `WriteError` (`fatal`, `not_sent`).
  Nothing is sent.
- `notion_core.writes.open_session()` returns a `Session` whose reader and
  writer share one connection, pacing clock, budget and counters, and close
  together. Writes stay single-attempt.
- `notion_core.pacing.SharedPacer` paces sessions in separate processes of
  one OS user through a SQLite file in a private directory: turns are
  granted at least the configured interval apart, bounding the average
  request rate, and a `Retry-After` seen by one delays the others' later
  turns, for at most 900 seconds. A granted request is sent without a
  further check, so a process delayed after its grant can send close to
  another, and a request already granted when a cooldown is recorded is
  still sent. Waits are bounded, including the wait for the lock a process
  takes while opening the state, and count as waited; the pacer fails
  closed when its state cannot be used. It needs POSIX file permissions:
  on other platforms, such as Windows, construction raises
  `NotImplementedError`. Pass it as `shared_pacer`.
- `RequestEvent`, `RequestCounters` and `RequestObserver` (the `on_request`
  callback type) are exported from the package root. None of these options
  is on by default; without them, reads, writes, defaults and errors are
  unchanged.
- Public names for types used in signatures: `blocks.Content`,
  `bulk.Operation` and `writes.UploadStream`. `schema`, `document` and
  `values` now list their public names in `__all__`.

### Fixed

- `values.decode()` now rejects non-null `next_url` markers on properties
  and nested rollup results, including falsey markers. Handle `ValueError`
  instead of relying on a potentially truncated value. Raw `get_page()`
  without property selection still preserves these markers.
- `query_pages()`, `iter_block_children()` and paginated `iter_property_items()`
  now reject contradictory completion metadata on every returned item of
  every batch, and on the final batch and its property descriptor. This applies even
  without `filter_properties`. Handle `ReadError` (`malformed` or
  `incomplete`) before using earlier batches; no items from the failing
  batch are yielded.
- `Writer.append_children()` with `after` no longer rejects a receipt that
  also lists neighboring siblings when one simple paragraph (a single text
  span, no nested children) was sent. It returns only the one result that
  matches the sent content under the requested parent, directly after the
  anchor when the anchor is listed. Ambiguous, contradictory, partial or
  malformed receipts are still `malformed` with outcome `unknown`, including
  partial flags in any `request_status`, inline children on any paragraph,
  a neighboring paragraph whose rich text or known mention fails the
  documented structural checks, a date mention whose timestamp offset is
  out of range (such as `+05:99`), and a template mention whose subtype is
  not a string. Matching content does not prove the returned ID is new, and
  the adjacency check is conservative: compare or read the parent's
  children to confirm identity and order. Other appends still require one
  result per sent block.

## [0.2.0] - 2026-12-20

### Changed

- `iter_property_items()` now rejects a single Files item that signals
  further results or incomplete work before yielding it. Existing read
  signatures and the default Notion API version (`2025-09-03`) are unchanged.

### Added

- Inventory templates and views with `Reader.iter_templates()`, `iter_views()`
  and `get_view()`. Create a database with its initial schema, create or patch
  a view, or select a template with `Writer.create_page(template_id=...)`.
  Template application is asynchronous; writes are never retried.
- `Writer.upload_file()` for binary streams, `Reader.get_file_upload()` for
  upload state, `notion_core.media` placement builders and
  `Writer.update_page_cover()`. Each upload and attachment step is attempted
  at most once. Page creates and property updates now enforce the 500,000-byte
  JSON request limit even without children.
- `notion_core.blocks` builders, `Reader.get_block()` and single-attempt
  `Writer` methods for initial page children, appending children, updating a
  block and moving a page to or from trash.
- `Reader.get_document()` returns a detached `Document` with completed page
  properties, ordered native blocks and explicit gaps on opt-in partial reads.
- `Reader.get_schema()` and offline `Schema` snapshots with property
  lookup and structural diffs. `notion_core.values` validates, encodes and
  decodes properties locally without changing raw reads or writes.
- `notion_core.writes`: `open_writer()` and `Writer.create_page()` for a
  single page creation without retries. `WriteError.outcome` distinguishes
  unsent requests, rejections and writes that may have succeeded.
- `Writer.update_page_properties()` sends only the supplied properties in
  one PATCH, without reads or retries, and checks the returned page ID.

### Fixed

- Document reads reject contradictory completion metadata on pages and
  properties and accept unhashable string subclasses as page IDs.
- `Document.plain_text()` places body gaps at the affected block or after
  its retained children, before the next sibling.

## [0.1.0] - 2026-12-18

First release.

### Added

- `open_reader()` and `Reader`: a read-only, synchronous session built on
  the notion-client Python SDK, with `get_database`, `get_data_source`,
  `get_page`, `query_pages`, `iter_block_children` and
  `iter_property_items`. Results are Notion's JSON as plain dicts; the
  iterators are lazy and follow every cursor.
- `ReadError` with the kinds `invalid`, `denied`, `missing`, `blocked`,
  `limited`, `transient`, `incomplete`, `malformed`, `closed` and `fatal`,
  and the attributes `status`, `code` and `retry_after`. Messages never
  interpolate the token or copy Notion's message text, and `code` holds only
  error codes Notion documents. It survives pickling and copying.
- Checks on every answer before anything in it is returned: object types,
  including the item type of each list endpoint, list envelopes,
  `request_status` on every kind of answer, and cursors that are missing,
  left over, repeated, cannot be encoded or contain the token (as given or
  once percent-decoded). Queries skip data sources in their results.
- Bounded retries owned by the reader (`max_attempts`), honouring
  `Retry-After` up to 30 seconds and raising the error with `retry_after`
  when Notion asks for longer, with full-jitter backoff otherwise, and pacing
  shared by all methods of a reader (`min_interval_seconds`).
- Validation of IDs and arguments before anything is built or sent,
  including refusing the token where an ID goes. Query filters and sorts are
  copied, as JSON, when a query starts; keys that collide once converted to
  JSON strings (`1` and `"1"`) are refused.
- `trust_env` (default `False`) to let httpx read proxy and certificate
  settings from the environment.

[Unreleased]: https://github.com/layline-dev/notion-core/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/layline-dev/notion-core/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/layline-dev/notion-core/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/layline-dev/notion-core/releases/tag/v0.1.0
