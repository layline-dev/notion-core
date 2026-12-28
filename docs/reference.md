# notion-core reference

The detailed rules behind the [README](https://github.com/layline-dev/notion-core/blob/main/README.md).
Details here that are not in the README (exact punctuation, limits and log
wording) may change in a minor release.

## Arguments

`open_reader()` checks every argument before it builds anything, and raises
`ReadError` with kind `invalid` naming the argument, never its value.

- `token`: printable ASCII without spaces (it goes into an HTTP header).
- `notion_version`: `YYYY-MM-DD` in ASCII digits. The shape is checked, not
  the date; Notion rejects versions it does not know.
- `timeout_seconds`: above 0 and at most 86 400. It applies separately to
  connecting, sending, waiting for the answer and waiting for a pooled
  connection; it is not a deadline for the whole request. The SDK receives
  it in whole milliseconds, at least 1 ms.
- `max_attempts`: an integer of at least 1.
- `min_interval_seconds`: from 0 to 86 400.
- `trust_env`: `True` or `False`.
- `on_request`: a callable or `None`.
- `request_budget`: an integer of at least 1, or `None`.
- `shared_pacer`: a `notion_core.pacing.SharedPacer`, or `None`.

IDs are checked when a method is called, before anything is sent:

- Object IDs (database, data source, page, block) are UUIDs in ASCII hex,
  with or without dashes. Braces, `urn:uuid:` and path characters are
  refused, so an ID can never add a path segment or a query. Requests use
  the validated string contents, preserving case and dash placement even
  for string subclasses.
- A property ID is the `id` of the property exactly as Notion returns it,
  often percent-encoded (`%3AUPa`). It may contain letters, digits,
  `-._~!$&'()*+,;=:@` and complete `%XX` escapes, and goes into the request
  path unchanged: escapes stay encoded, and how a server decodes them is up
  to the server. After one decoding pass it must not be `.` or contain `..`,
  so `%2E%2E` is refused while the double-encoded `%252E%252E` is sent as
  given.
- No ID may contain the token, as given or after one percent-decoding pass.
- `page_size` for `iter_block_children` is an integer from 1 to 100.

## Query filter and sorts

`filter` is a mapping and `sorts` a list or tuple of mappings, or `None`.
Their contents must be JSON-compatible: dicts, lists, tuples, strings,
finite numbers, booleans and `None`. They are encoded the way httpx encodes
a request body (`json.dumps` with `ensure_ascii=False` and
`allow_nan=False`, then UTF-8), and decoded again into an independent copy
when `query_pages()` is called. That means:

- Changing your own objects later, even between pages, does not change what
  is sent.
- Values that cannot be encoded as JSON fail when `query_pages()` is
  called, with kind `invalid`: NaN or infinity, sets, bytes, other objects,
  a string with a lone surrogate, an integer with more digits than the
  interpreter converts to text, or nesting too deep for the `json` module
  to encode. Exceptions raised by custom containers while their contents
  are being read may propagate unchanged.
- String subclasses, such as members of a `(str, Enum)`, are sent as their
  string value.
- Keys that are not strings are converted as `json.dumps` converts them:
  `1` becomes `"1"`, `True` becomes `"true"`. Other key types are refused.
  A mapping whose keys collide once converted, such as `1` and `"1"`, is
  refused as `invalid`: `json.dumps` would send both, a duplicate key.

Filters, sorts and the content Notion returns are application data. The
reader does not inspect them for secrets.

## Selecting page properties

`Reader.query_pages` and `Reader.get_page` accept keyword-only
`filter_properties: Sequence[str] | None = None`. Omit it or pass `None`
for unchanged requests and checks. Selection limits the properties requested,
not the rows: use Notion's `filter` and `sorts` as usual. There is no schema
lookup, per-row GET or local trimming of extra fields.

Pass 1–100 distinct nonblank strings, not a single string or bytes. The
retrieve limit of 100 is also a conservative library limit for queries.
Use exact names or IDs as returned, including case, spaces and percent
escapes. The reader snapshots the sequence at call time and rejects invalid
Unicode, controls and the token (including after one percent-decoding pass).
The SDK sends each string as a repeated URL query parameter on every cursor
and retry, not in JSON. For example, `%3AUPa` becomes `%253AUPa` on the
wire so one query decoding pass recovers the original ID.

Before yielding any page of each batch, even an intermediate one, the reader
checks page UUIDs for duplicates across the query and verifies the data
source parent. A single page must match the requested UUID. Each selector
must match exactly one property by name or raw ID; two selectors cannot
identify the same property. On both reads, no other property on the page
may share a selected raw ID. Throughout a query, including within a batch,
each selector must resolve to the same exact raw ID and property type.
Selecting by ID allows the display name to change. Missing, ambiguous or
malformed selections fail the read rather than counting as blank. Returned
pages stay raw, including unrelated extra properties, null, false, zero and
empty values. An empty query cannot confirm selectors.

Explicit partial or incomplete results, contradictory cursors and ambiguous
previews fail the read. Selected relations require `has_more: false` and
valid page IDs. Title, rich text, people and rollup arrays at or above 25
items also need an explicit false flag. These checks are not a decoder or
a guarantee that complex rollups are complete or hidden data is visible.
If a preview is insufficient, requery with a narrower selection to obtain
page IDs, then explicitly exhaust `iter_property_items(page_id, property_id)`
for the affected property using its raw ID.

Exhaust the entire query before acting: earlier batches cannot be recalled.
For Notion's 10,000-result limit the reader uses `request_status`, not a
row count. It never partitions a query automatically.

## Response checks

Each answer is checked before anything in it is returned.

- A single object must be a JSON object whose `object` is `database`,
  `data_source`, `page`, `view`, `file_upload` or `block`, as asked for.
- Terminal responses require `has_more` absent or exactly false, and
  `next_cursor`, `next_url` and `incomplete_reason` absent or null. This
  applies to view details and references, database and view creation, view
  updates, `get_block`, `update_block`, `set_page_in_trash`, creation with
  children or a template, the append envelope and each appended block, upload receipts,
  `get_file_upload`, `update_page_cover`, page creates and property updates
  that attach uploads, and a `files` property returned as a single
  `property_item` rather than a paginated list.
- Except for template inventory, paginated reads require `object` `"list"`,
  a `results` array and a boolean `has_more`. Items have the endpoint's type:
  `view` for view inventory, `block` for block children, `property_item` for property items, and
  `page` for queries. A query can also return data sources (notion-client
  3.1 describes the endpoint as returning "a list of Pages and/or Data
  Sources"); those are skipped. Any other item, including one whose
  `object` is missing, empty or not a string, makes the batch `malformed`.
- With `has_more` true, `next_cursor` must be a non-empty string that can be
  encoded as UTF-8, has not been seen before in the same iteration, and
  does not contain the token as given or once percent-decoded. The cursor
  is sent exactly as received. With `has_more` false, `next_cursor` must be
  null or absent. For queries, block children and property lists, every
  returned item, on every batch (skipped `data_source` results are not
  returned), and the final batch and any final property descriptor must
  not advertise more results: `next_cursor`, `next_url` and
  `incomplete_reason` must be null or absent, and `has_more`, `partial` and
  `is_partial` must be false when present. The same `request_status`
  checks apply to these items and descriptors. These general checks do not
  inspect nested property values; explicit property selection adds the
  checks above. An
  intermediate property descriptor may include `next_url`; the reader
  follows only the list cursor, never the URL.
- `request_status`, when present at the top level of an answer (a list, a
  single object, or a single property item), must indicate completion and
  must not contain a non-null `incomplete_reason`. On reads, a status type
  of `"incomplete"` raises `ReadError` with kind `incomplete`; other invalid
  statuses are `malformed`. On writes, an incomplete or invalid receipt
  raises `WriteError` with kind `malformed` and outcome `unknown` because
  the mutation may have succeeded. View inventories also check each view's
  status. Appends check each returned block's `request_status`.
  Document snapshots add the checks described below.
- `iter_property_items` accepts a single `property_item` as the first
  answer, for properties that are not paginated. A later page must be a
  list.

A batch that fails a check yields nothing, so every item an iterator has
yielded came from a batch that passed.

## Errors

| Answer or failure | `kind` |
|---|---|
| `public_api_request_blocked` as the error code or as `additional_data.rate_limit_reason`, at any status | `blocked` |
| 429 or 529 | `limited` |
| 401 or 403 | `denied` |
| 404 | `missing` |
| 400 with code `validation_error` | `invalid` |
| 409, or 500 to 599 | `transient` |
| A timeout, a connection that could not be made or broke, a body that cannot be decompressed, or a 2xx answer that is not JSON | `transient` |
| Any other status (a redirect, another 4xx, 600 or above), a local protocol error, an unsupported scheme, a proxy error, or an unexpected exception | `fatal` |

`code` is kept only when it is one of the codes Notion documents; any other
value is dropped and the status decides the kind. A code that happens to
equal the token still classifies the error but is not copied.

The message names the status, a documented code, or the type of a local
failure. It never contains Notion's error message. A `ReadError` is never
chained to the SDK or httpx exception that produced it. If a read is made
inside an application's exception handler, Python may keep that
application's exception as its context. Exceptions that are not read
failures, such as `KeyboardInterrupt`, are not translated.

## Retries and pacing

Only `limited` and `transient` failures are retried, up to `max_attempts`
attempts in total. The SDK's own retries are turned off, so one attempt is
exactly one HTTP request. A data source query is a read and is retried like
the others.

- `Retry-After` is read as seconds (ASCII digits, optionally with a
  decimal part) or as an HTTP date. A date in the past means 0. A date
  without a zone (`-0000`) is taken as UTC.
- A `Retry-After` of up to 30 seconds is waited for.
- A longer one is not waited for and not retried: the error is raised with
  `retry_after` set, or `None` if the number is too large for a float.
- Without a usable `Retry-After`, the wait is a random time between zero and
  `min(30, 2 ** (attempt - 1))` seconds.

`min_interval_seconds` is the least time between the end of one request and
the start of the next on the same reader. It covers all methods, retries
and the pages of an iteration. Separate sessions do not share pacing unless
they are the reader and writer of one `open_session()`, or use a
[shared pacer](#shared-pacing).

### Combining the controls

None of the following changes a default: reads still make one attempt and
do not wait between requests, and a write is always one attempt. Before
each attempt, in this order:

1. The budget is checked. If it is used up, nothing is sent and nothing is
   waited for.
2. The session waits out `min_interval_seconds` since its own last request.
3. A shared pacer waits for this session's turn among all sessions using
   the same directory and alias, and for any recorded cooldown.

After a failed read, the retry rules above decide whether to try again;
the wait before a retry comes from `Retry-After` or backoff, and the steps
above then run again. A retry the budget would not allow is not made: the
last failure is raised unchanged, with the note
`Not retried: the request budget is used up.`, after no further wait.

A typical setup for several processes sharing one integration's rate limit
(Notion documents an average of three requests per second):

```python
pacer = SharedPacer(directory, alias="main", interval_seconds=0.35)
reader = open_reader(
    token=token, max_attempts=3, request_budget=500, shared_pacer=pacer
)
```

## Request events, counters and budget

`on_request`, given to `open_reader()`, `open_writer()` or `open_session()`,
is called with one `RequestEvent` after every attempt has ended,
successful or not, before the result is checked or returned. An attempt is
one call into the SDK, which sends one HTTP request (the SDK's own retries
are off); see below for a call that fails first. Retries are separate
attempts. A `RequestEvent` is a frozen dataclass with:

- `endpoint`: one of `databases.retrieve`, `databases.create`,
  `data_sources.retrieve`, `data_sources.update`, `data_sources.query`,
  `data_sources.list_templates`, `views.list`, `views.create`,
  `views.retrieve`, `views.update`, `pages.retrieve`, `pages.update`,
  `pages.create`, `pages.properties.retrieve`, `blocks.retrieve`,
  `blocks.update`, `blocks.children.list`, `blocks.children.append`,
  `file_uploads.create`, `file_uploads.retrieve`, `file_uploads.send`,
  `file_uploads.complete`, or `other`. New families may be added in a minor
  release.
- `method`: the HTTP method, or `""` if the SDK failed before building a
  request.
- `status`: the HTTP status, or `None` when no answer arrived (a timeout or
  a broken connection).
- `duration_seconds`: monotonic time the attempt took.
- `attempt`: 1-based, counting retries of the same read. Always 1 for writes.
- `rate_limited`: `True` for a `limited` failure or a `rate_limited` code,
  except when the integration is `blocked`.
- `retry_after`: the `Retry-After` seconds of a failed attempt, as on
  `ReadError.retry_after`, or `None`.

An event never holds a URL, query, object or property ID, request or
response body, header, token, or anything from Notion's error text.

The callback runs on the calling thread, inside the request. An exception
it raises (an `Exception`, not `KeyboardInterrupt` or other
`BaseException`) is dropped, counted in `observer_errors`, and does not
change the result, the error raised, or its context. A request made from
inside the callback is refused (`fatal`, counted in `refused`). Keep the
callback quick: it delays the caller.

`reader.counters`, `writer.counters` and `session.counters` return a
`RequestCounters` snapshot, a frozen dataclass:

| Field | Counts |
|---|---|
| `attempts` | Attempts made, retries included: SDK calls, each normally one HTTP request |
| `succeeded` | Attempts Notion answered successfully, even if the answer then failed a check |
| `failed` | Failed attempts, as a read-only mapping from `ReadError` kind to count |
| `rate_limited` | Attempts with `rate_limited` set on their event |
| `refused` | Requests or retries not sent because of the budget, shared pacing or a request from the callback |
| `waited_seconds` | Seconds slept for `min_interval_seconds`, shared pacing and retry waits, plus seconds shared pacing waited for its locks, including before a refusal |
| `observer_errors` | Exceptions the callback raised |

A snapshot describes one session in one process at the moment it was taken.
It is not shared between processes and cannot be pickled; send its fields
instead.

One attempt is one call into the SDK. If that call fails before an HTTP
request is built, it still counts in `attempts` and uses the budget, and
its event has an empty `method` and no `status`.

`request_budget` limits the attempts a session sends over its whole life,
retries and every page of an iteration included. When the next attempt
would exceed it, nothing is sent: a read raises `ReadError` with kind
`fatal` (the session will never send again, so retrying does not help; the
message says the budget is used up), and a write raises `WriteError` with
kind `fatal` and outcome `not_sent`. The budget does not reset; open a new
session for more.

## Sessions

`open_session()` in `notion_core.writes` takes the arguments of
`open_reader()` except `trust_env`, which is always off, as for a writer. It
returns a `Session` with `reader`, `writer`, `counters` and `close()`, and is
a context manager. The reader and writer share one SDK client and httpx
client, one `min_interval_seconds` clock, one shared pacer, one budget and
one set of counters.

`max_attempts` applies to the reader only. Every write, including the reads
`update_schema` makes before and after its PATCH, is one attempt and never
enters the read retry loop. Closing the session, the reader or the writer
closes all of them; later use raises `ReadError` or `WriteError` with kind
`closed`. A failure while closing the session raises `ReadError` (`fatal`).
Use a session from one thread. `open_reader()` and `open_writer()` work as
before and each open their own connection.

## Shared pacing

`notion_core.pacing.SharedPacer(directory, *, alias, interval_seconds)`
coordinates sessions in separate processes on one machine. Give every
process the same absolute directory, alias and interval for one
integration, and distinct aliases for different integrations:

- `directory`: an existing absolute path. On POSIX it must be a real
  directory (not a symbolic link) owned by the current user, with no
  permissions for group or others (mode 0700). It is not created.
- `alias`: 1 to 64 ASCII letters, digits, `_` or `-`. Use a plain name,
  never a token or user data. Only its SHA-256 is stored, which does not
  make it secret.
- `interval_seconds`: from 0.001 to 30.

Invalid settings raise `ValueError`. Shared pacing needs POSIX file
ownership and permissions: on other platforms, such as Windows,
constructing a `SharedPacer` raises `NotImplementedError` (a
`RuntimeError`). Nothing else in the package needs a `SharedPacer`.

Nothing is read or written until the first attempt. The pacer keeps one SQLite file, `notion-pacing.sqlite3`, in
the directory, created with mode 0600 and holding only the alias digest and
a wall-clock deadline. One pacer may serve several sessions and threads.
Only shared pacing needs Python's `sqlite3` module.

What it guarantees, for processes using the same directory and alias:

- Turns are granted at least `interval_seconds` apart, by the wall clock,
  across all of them, so their average request rate is bounded by the
  interval. Each grant is decided and recorded in one SQLite transaction
  just before sending. Grants are spaced, not the moments requests leave: a
  granted request is sent without a further check, so a process delayed
  between its grant and its send can send close to another, and a request
  already granted when another process records a cooldown is still sent.
  Nor is the arrival of requests at Notion or their completion spaced.
- A `limited` failure (429 or 529) with a usable `Retry-After`, seen by any
  of them on a read or a write, delays every later grant until it has
  passed. It extends the shared deadline and never shortens it. A missing
  or unreadable `Retry-After` adds no cooldown. At most 900 seconds is
  recorded from one answer; the session that received it still sees the
  full value in `retry_after`. Other sessions may therefore send again after
  900 seconds even when Notion asked for longer. When the shared state is
  available, a remaining cooldown longer than the 30-second wait bound
  refuses their attempts with kind `limited`, not `fatal`; a failure to use
  the state is still `fatal`, as described below.
- Waits are bounded. One admission waits at most 30 seconds in total and
  looks at most 64 times. Each look waits at most 0.25 seconds for the lock
  this process holds while it checks and opens the state file, and at most
  0.25 seconds for another process's transaction, each cut to the time the
  admission has left when it starts; either wait running out refuses the
  attempt with kind `fatal`. A file system call already in
  progress is not interrupted. A wait that would pass the bound is not
  started: the attempt is refused with kind `limited` and `retry_after` set
  to the remaining cooldown when it is known. Time slept between looks and
  time each look or recorded cooldown waited for either lock are counted in
  `waited_seconds`, also when the attempt is then refused.
- It fails closed. If the directory or file is not private, is a symbolic
  link or is missing, or the state cannot be read or updated (locked too
  long, not a database, an invalid stored deadline), nothing is sent: a
  read raises `ReadError` and a write raises `WriteError` with outcome
  `not_sent`, both with kind `fatal`. Messages never contain the path.
- A write that waits is still sent at most once; shared pacing never
  retries a write.
- If a cooldown could not be recorded, the error raised for that answer
  carries the note `The shared cooldown could not be recorded.`, the read
  is not retried, and the same pacer keeps the cooldown and records it with
  its next successful look.

What it does not protect:

- Processes running as different OS users cannot share it, by design: the
  directory and file must belong to one user and admit no one else, because
  anyone able to write the state could delay or defeat every other
  participant. Run agents that must share one integration's rate under one
  OS user, or coordinate them through a service of your own. Do not make the
  directory group-writable. Processes on
  different machines, or with different directories or aliases, do not
  coordinate.
- It is not a lock: it cannot recall an admitted request, guarantee
  fairness between waiters, or limit requests made by code that does not
  use it.
- It trusts the wall clock. A deadline more than 900 seconds ahead, as left
  by a clock that moved back, is treated as 900 seconds ahead.
- Deleting or replacing the file while sessions run loses recorded
  cooldowns. A crashed process leaves committed state intact; SQLite rolls
  back an unfinished transaction.

## Logging

- `notion_core`, at `INFO`: one record per retry, with the kind, status,
  attempt number and wait. At `WARNING`: a failure to close the reader
  after an error inside its `with` block. No record carries the token or
  Notion's message text.
- The SDK's logger is created outside the logging tree, with a handler that
  discards every record. It never reaches your handlers.
- httpx logs each request line at `INFO`; it can include object IDs, property
  names and IDs, and cursors. Selectors are visible in URLs, including to
  proxies. Avoid sensitive names or redact request logs.
  httpcore logs connection steps and the status and headers of each
  response at `DEBUG`. Configure those loggers as your application needs.

## Environment

By default the reader reads no environment variables or configuration
files: httpx's proxy variables, `SSL_CERT_FILE` and `SSL_CERT_DIR` are
ignored, and certificates are verified against the certifi bundle httpx
uses. `trust_env=True` lets httpx read them.

## Provisioning

`Writer.create_database(*, parent_page_id, title, initial_data_source)`
creates a non-inline database below a page. The title is one nonblank text
span. Supply only `properties`, a nonempty mapping of names to native
creation definitions. The terminal receipt must identify the requested page,
a distinct database and exactly one distinct source (`id`, `name`). This
rule applies to creation, not to existing databases: select an existing
source by verified identity, never by position. Check the database ID,
parent and source inventory with `get_database`, and the source's ID and
parent with `get_data_source` or `get_schema(...).raw` before relying on them.

Create the target source before defining a dependent relation. Under
`relation`, supply its `data_source_id`, `type` (`single_property` or
`dual_property`) and the matching empty object. A dual relation can add a
reciprocal property to the target data source. Read both schemas after
creation. Verify the direction and target, and match any reciprocal
`dual_property.synced_property_id` to the property ID in the other schema.
Keep exact property IDs, not display names.
There is no standalone source creation, migration, replacement or repair.

`iter_templates(data_source_id)` reads the `templates` array (`id`, `name`,
`is_default`), not `results`; no `object` marker is required. No template is
selected automatically. Pass `template_id` to `create_page` only with a
`data_source_id` parent and no `children`. The terminal page receipt must
identify that source and a new page distinct from the source and template.
It confirms neither template membership nor completion. Application is
asynchronous: a blank page is not a failed create. Inspect `get_page` or
`get_document` later if needed. There is no polling or template authoring.

`iter_views(database_id)` yields raw references (`object: view`, `id`) from
`type: view` lists with a `view` object. Neither inventory expands items.
Both require `has_more` and `next_cursor` (null at the end) and follow
nonblank cursors even through empty batches. On every batch, including
those with `has_more: true`, top-level `next_url` and `incomplete_reason`
must be absent or null. Finish iteration before acting.
`get_view(view_id)` checks a terminal view's ID, database parent and layout.
Partial views can omit name and source. Dashboards can have a null source.
Do not treat missing data as proof of a match.

- `Writer.create_view(*, database_id, data_source_id, raw_view)` requires
  `name` and `type` (`table`, `board` or `timeline`). The receipt must match
  both IDs and layout; a partial receipt without source leaves outcome unknown.
- `Writer.update_view(view_id, *, raw_changes)` sends only the settings you
  supply: `name`, `filter`, `sorts`, `configuration`. The last three are
  optional on creation too. No null top-level fields, layout switch,
  reparenting, dashboard placement or implicit container creation. The
  response must identify the requested view; it may be partial. Only `table`,
  `board` and `timeline` views are supported, even for a name-only PATCH.
  Verify the view's scope and layout before dispatch. The writer does not
  read or merge the view implicitly or guarantee remote preservation.
- Use native property or timestamp filters (including `and`/`or`), sorts
  with `property` and `direction` (`ascending`/`descending`), and configuration
  with matching `type`. A name-only patch needs no configuration.
- In a supplied configuration, `group_by` is optional for a table and required
  for a board. A timeline requires `date_property_id` and rejects `group_by`.
  For status grouping, supply `type: status`, `property_id`, `group_by: option`
  and a `sort` object such as `{"type": "manual"}`. Its `type` may also be
  `ascending` or `descending`. `hide_empty_groups` is an optional boolean.
- Optional `properties` entries pair `property_id` with boolean `visible`.
  Column IDs must be unique after one percent decode (`A%2Fb` and `A%2fb`
  identify the same column). Core sends IDs unchanged. Pass them as returned
  and verify membership and types with `schema.by_id()`; Core doesn't check
  the whole DSL.

These operations return raw dicts. New write payloads are copied and checked
against the 500,000-byte limit before pacing. As with other writes, record
receipts and unknown outcomes separately; never replay an uncertain operation.
A successful response does not establish permissions, membership, saved
settings or business correctness. All comparisons and next steps are yours.

### Linked views

`Writer.create_linked_view(*, parent_page_id, data_source_id, raw_view,
after_block_id=None)` creates a new linked database on the page and a view
of an existing source. It sends one `POST /v1/views` without reading first.
Omit the anchor to append. Otherwise `create_database.position` specifies
`{"type": "after_block", "block_id": …}`. Keep routing out of `raw_view`;
the same layout, filter, sort and configuration rules as `create_view` apply.
For example, a table can use `filter={"property": relation_property_id,
"relation": {"contains": page_id}}` with a page UUID.

Before sending, verify the page, the anchor's membership among its direct
children, the source, and any relation property, target and predicate. Save
an ordered baseline of the page's children and relevant views and journal
intent before dispatch. Page, source, anchor (if supplied), new view and
new database IDs must all be distinct, ignoring case and UUID dashes.

Journal the returned view `id` and linked `parent.database_id`. The receipt
must match the layout and explicitly identify the requested `data_source_id`.
Read back the parent's children to check placement, then verify the linked
view's source, saved predicate and actual result membership. A malformed or
source-less receipt leaves the outcome `unknown`. Reconcile against the
baseline; never replay the POST on uncertainty or a failed readback.

## Targeted schema updates

`Writer.update_schema(data_source_id, *, expected, additions, updates, related=None)` takes
an active, complete `Schema` with a database parent and one title. Both
mappings are required; one may be empty. Supply only the following changes:

- Key additions by fresh name. Use `{"rich_text": {}}` with an optional
  string `description`, or add a reciprocal self-relation with one forward
  entry: `{"relation": {"data_source_id": source_id, "type": "dual_property",
  "dual_property": {"synced_property_name": "Other"}}}`. Reserve both names;
  do not send the reverse entry. Both new IDs, targets and reciprocal names
  and IDs are checked.
- For new number and select properties, pass for example
  `additions={"Quantity": {"number": {"format": "number"}}, "Priority":
  {"select": {"options": [{"name": "Low"}, {"name": "High"}]}}}, updates={}`.
  Only the literal `number` format is supported. Supply an ordered list of
  1–1,000 name-only options. Names must be nonblank, trimmed, comma-free and
  unique ignoring case and whitespace differences. Both responses must match
  the format and option names in order, with unique, stable option IDs.
  Editing existing select options is not supported.
- Key updates by exact property ID, including percent escapes, not name.
  Avoid collisions with names, IDs and decoded aliases. For rich text send
  only a new `name`, `description` or both. No nulls, deletion, type changes
  or rewiring.
- For Status send an option delta, e.g. `{"status": {"options":
  [{"id": existing_id, "color": "blue"}, {"name": "New", "color": "green",
  "group": "To-do"}]}}`. Existing IDs accept color, description or an
  explicit group move. New options require a unique trimmed name (ignoring
  case), color and group; description is optional. Groups must resolve to
  `To-do`, `In progress` or `Complete`. Every option must belong to exactly
  one group. The edited status must expose `default_option` as an exact
  option name or null. Both responses must preserve that value and the
  relative order of options that stay in each group.
  The PATCH includes every retained ID in order with only explicit
  edits, then the additions (1,000 total maximum). No option renames,
  removal, group definitions or default changes. The global option order can
  differ between responses, but each new name must keep its assigned ID.

- Add a formula with `additions={"Score": {"formula": {"expression":
  'prop("Units") * 2'}}}`. Supply only a nonblank expression string. Core
  neither parses nor evaluates it. Both the receipt and readback must match
  the exact expression, including whitespace.

For a cross-source change only, pass a complete `Schema` snapshot of the
other data source as `related`. The two data sources must be distinct but may share a database.
Supply exactly one addition and `updates={}`. Bulk operations do not accept
cross-source changes.

- To create a reciprocal relation, use `additions={"Items": {"relation":
  {"data_source_id": other_id, "type": "dual_property", "dual_property":
  {"synced_property_name": "Group"}}}}`. Reserve `Items` on the primary
  source and `Group` on the related source. Send neither a reverse entry
  nor a generated ID. Both sides must point back to each other by name and
  ID and target the sources and databases of the two snapshots. Existing one-way
  relations cannot be converted. No rows are written.
- To sum across an existing relation, use `additions={"Total": {"rollup":
  {"relation_property_id": rel_id, "rollup_property_id": number_id,
  "function": "sum"}}}`. Use exact property IDs, including percent escapes:
  the relation belongs to `expected`, the number to `related`. Returned
  names, if present, must agree. To sum over the new reverse relation above,
  read fresh snapshots, swap the source roles and use the generated ID
  of `Group` as `rel_id` in a separate call.

Each complete snapshot and the PATCH body are limited to 500,000 bytes of
encoded JSON. Invalid inputs fail locally. `related` is never sent in the
PATCH. When supplied, it adds a second GET before the PATCH and another
following the primary readback. Both parents and all unrelated property
definitions must be preserved. A failed related read after dispatch means
`unknown`. The return value is still the primary `Schema`.

In the writer session a GET checks the parent,
active state and full property definitions against `expected`. Drift or a
failed preflight means `not_sent`. One PATCH follows, then a GET after a
complete, matching receipt. Only the verified readback is returned as a
`Schema`. This is not compare-and-swap: concurrent edits can race the PATCH.
Serialize writers where possible. A definitive rejection is `rejected`;
a lost response or failed verification is `unknown`. Never replay blindly.
Save the baseline and intent, fetch the current schema, compare IDs and
configurations and decide in the consuming application how to reconcile
local customizations. Core does not choose a merge policy.

## Page creation

`Reader` remains read-only. The separate `notion_core.writes` module offers
`open_writer()`, `Writer` and `WriteError`. `Writer.create_page()` sends a
single POST and never retries it. The returned page must have an ID of 32
hex digits, either undashed or dashed in the standard 8-4-4-4-12 form.
If the response includes `parent`, its IDs must follow the same rules and
its parent type and ID must match the request, ignoring ID case and dashes.
This checks the POST response only, not a readback. A malformed response
leaves the outcome `unknown`: the page may already exist.

## Native content

`notion_core.blocks` builds detached dictionaries without I/O. `paragraph`,
`heading` (keyword `level=2`, 1–3), `bulleted_item`, `numbered_item`,
`to_do` (keyword `checked=False`) and `quote` take one string or a sequence
of explicit `text` spans. `divider()` takes no arguments. `text(content, *,
link=None, bold=False, italic=False, strikethrough=False, underline=False,
code=False, color=None)` accepts a URL string and native annotation colors.
Builders copy and validate each span's fields, including annotations, without
retaining caller-owned mappings. Invalid inputs raise `ValueError`. No Markdown
or automatic splitting.

- `Writer.create_page(*, parent, raw_properties, children=None, template_id=None)` omits
  children for `None`. Otherwise the children go in the same POST and the
  response must identify the parent. With children or a Files upload, the
  new page ID must differ from the requested page or data source UUID. An
  echoed parent must be unambiguous; only a data source parent may include
  `database_id`. Without children or a template the echo remains optional. These checks
  do not prove that child content or attachments were saved.
- `Writer.append_children(parent_id, *, children, after=None)` sends one
  ordered PATCH to `/v1/blocks/{parent_id}/children`. Omit `after` to append
  at the end. The sibling ID must differ from the parent UUID, ignoring case
  and dashes. `2025-09-03` sends `after` directly;
  `2026-12-01` sends `position: {type: after_block, after_block: {id: …}}`.
  Other revisions refuse positioning before dispatch. Returns the raw list
  envelope only after checking completion, count, ordered types, unique IDs
  distinct from the parent and anchor, and a matching page or block parent
  for every top-level result. If you sent
  nested children, an explicit `has_children: false` on their top-level block
  contradicts the request and is rejected as `malformed`/`unknown`. Neither
  `true` nor an omitted flag proves the nested content was persisted.
  A positioned append may be answered with more results than were sent,
  including neighboring siblings, in no documented order. This is accepted
  only when `after` is given and the request is one paragraph with exactly
  one span of type `text` and no nested children. Neither the receipt nor
  any result, nor the `request_status` of either, may carry `partial`,
  `is_partial`, `incomplete` or `is_incomplete` other than `false`, nor
  unfinished pagination (`has_more`, `next_cursor`, `next_url`,
  `incomplete_reason`). Every result must be a well-formed block under the
  requested parent with a unique ID. Every paragraph among them, whether
  match, anchor or neighbor, must hold structurally valid rich text and no
  inline `children` (an empty list is allowed; `has_children: true` alone
  is allowed on the anchor or a neighbor). The structural checks are
  limited to: span type and payload object, boolean styles, known colors,
  `plain_text` and `href` (both optional; when present, `plain_text` is a
  string and `href` a string or null), text content and link, equation
  expression, and for mentions an ID (and a matching `object`, if present)
  for `page`, `user`, `database` and `data_source`; a valid ISO date or
  timestamp `start` (a timestamp offset is `Z` or `+HH:MM`/`-HH:MM` with
  hours 00 to 23 and minutes 00 to 59), an `end` of the same kind or null,
  and a string or
  null `time_zone` for `date`; a non-blank `url` for `link_preview` and
  `href` for `link_mention`; and a known `template_mention` subtype with a
  string value. Other mention subtypes need only an object payload. This
  is not general validation of all Notion sibling data. Exactly one result
  other than the anchor must match the sent content, link, styles and
  paragraph color; type or `plain_text` alone never matches. A text span's
  `plain_text` and `href` must agree with it. The match must not report
  children or trash, and if the anchor is listed the match must directly
  follow it. The envelope is then
  returned with `results` holding only that block. No match, several
  matches or any invalid result is `malformed`/`unknown`. No extra read or
  retry is made. Matching content is not proof that the returned ID is the
  newly created block: identity-sensitive callers must compare the parent's
  children before and after the append. This adjacency check is likewise
  conservative, not proof of placement: whether or not the anchor is
  listed, read the parent's children to confirm the persisted order. Other
  requests, and positioned receipts with one result per sent block, are
  checked as before.
- `Writer.update_block(block_id, *, raw_block)` sends one PATCH with just
  one supported text block key, e.g. `{"to_do": {"checked": false}}`.
  Supply only changed fields (`rich_text`, `color`, or to-do `checked`).
  `rich_text: []` clears text. No type, children, archive or metadata fields.
  Use the existing type; there is no preliminary lookup. Both this method
  and `Reader.get_block(block_id)` return the raw block after checking its
  type envelope and target UUID. Only the read uses read retries.
- `Writer.set_page_in_trash(page_id, *, in_trash)` sends just the boolean
  `in_trash` in one page PATCH on both revisions. The returned page ID and
  trash state must match; `archived`, if present, must agree.

For `create_page` and `append_children`, each block in a `children` array
may be a `Mapping[str, Any]`, including a read-only mapping or a nested
child. The writer snapshots each block before advancing the iterator.
This applies only to the block itself: its type-specific object, embedded
rich-text objects and raw property values still require JSON objects (`dict`).

Supply 1–100 blocks per children array, at most two levels and 1,000 total.
Nest under the type-specific `children` of a paragraph, list item, quote or
to-do. Each `rich_text` array holds 0–100 text spans. Both limits count
items actually yielded, not reported lengths or hints. The 101st item
rejects the entire array; an interrupted sequence never sends a prefix.
Span content and link URLs are limited to 2,000 UTF-16 units apiece.
Content requests are capped at 500,000 bytes using the SDK transport's
JSON encoding, including properties and positioning. Nothing is chunked.
Invalid inputs are `not_sent`; a malformed receipt means `unknown`. Use
separate reads to reconcile identity, order, content or trash state before
deciding how to proceed. Never retry blindly.

## File uploads

`Writer.upload_file(stream, *, filename, content_type, size=None)` reads from
an open binary stream at its current position. It never opens a path, fetches
a URL or closes the stream. Pass a printable basename (no quotes, slashes or
backslashes, at most 900 UTF-8 bytes) and a concrete MIME type like `image/png`
without parameters. Notion decides which formats the workspace accepts.

`size` is the exact positive number of bytes remaining. Omit it only if
`tell()` and `seek()` can measure the remainder and restore the position.
A declared multipart size is also checked when `seekable()` returns true.
`read(n)` must return at most `n` bytes, with `b""` only at EOF. Short reads
are combined. A one-byte EOF probe detects extra data and can consume that
byte. Even an unsuccessful call can advance the stream.

- Through 20 MiB, buffer the single part, create (`pending`) and send
  (`uploaded`). Above that, buffer the first part, create (`pending`) with
  the part count, send 10 MiB parts in order from 1 (`pending`), then
  complete (`uploaded`). The last part can be shorter. Memory scales with
  part size, not the entire multipart stream. Each step uses writer pacing.
- At most 1,000 parts and 5 GiB. Free workspaces have a 5 MiB limit; there
  is no plan lookup. The 500,000-byte JSON limit applies to page creates,
  property changes, block placements and cover changes, not binary parts.
- Each receipt must identify the same upload UUID and expected state.
  A non-null byte count must agree with the running total. A malformed,
  failed, expired or ambiguous result stops the sequence. No restart,
  part replay, implicit attachment or follow-up read.

### Attachment and expiry

The result is a frozen `notion_core.media.UploadReference` with `id` and
an optional aware `expiry_time`. It identifies a completed upload, not a
permanent asset or proof of attachment. Only construct a reference yourself
from independently verified completion. Attach within one hour of creation.
Check `ref.is_expired(at=now)` with an aware datetime before reuse. A null
deadline (possible after attachment) is not a guarantee of future validity.
The builders do not consult a clock, refresh state or perform I/O; the wire
dictionaries include the upload ID, not the deadline.

- `media.image_block(ref, caption=None)` and `media.file_block(ref,
  caption=None)` build children for append or creation. The optional keyword
  caption is plain text, at most 2,000 UTF-16 units.
- `media.files_entry(ref, name=None)` builds one entry for a raw `files`
  array. The optional keyword name uses the filename rules. A property
  update replaces the list; the raw page receipt does not verify each entry.
- `Writer.update_page_cover(page_id, cover=media.page_cover(ref))` patches
  only the cover, once. It checks the page identity and terminal response.
  For a cover or top-level appended media block, an echoed `file_upload`
  must match. Notion may return a hosted `file` instead. A hosted URL does
  not prove that the requested file was persisted.

### Recovery and renewal

`WriteError.outcome` describes the failed step, not the whole sequence.
Check `stage` (`validate`, `read`, `create`, `send`, `complete` or `attach`),
`upload_id` when known and unambiguous, and `part_number` when applicable.
Local attachment validation can fail before dispatch with `not_sent` and
both `stage` and `upload_id` unset. After dispatch, attachment errors have
stage `attach` and report the first checked spelling only when all references
identify one upload UUID.
A malformed upload-create receipt can still supply a checked upload ID for
lookup, not proof of success.
A local stream failure is `invalid` / `not_sent` even if earlier parts were
accepted. An `unknown` write may have succeeded. Stop rather than replay it.
`Reader.get_file_upload(upload_id)` returns the matching raw upload, including
`pending`, `uploaded`, `expired` or `failed` state. For `uploaded`, reported
part counts must agree. Sending all parts does not by itself complete a
pending upload. Do not attach pending, failed or expired uploads. Treat raw
responses and signed URLs as sensitive.

An upload deadline and a hosted file URL's expiry are separate. After an
uncertain attachment, inspect the page or its children separately. For a
fresh hosted URL, re-read the original block with `get_block`, or the page
and complete `iter_property_items(page_id, property_id)` results. A single
Files item advertising more results or incomplete work is rejected before
it is yielded. Verify the owner, block or property ID and type, then match
the original stable file identity. A name, list index, unchanged block ID
or new signature alone is not enough: someone may have replaced the image.
If identity is missing, changed or ambiguous, stop. No URL is downloaded
or renewed automatically.

## Page property updates

`Writer.update_page_properties(page_id, *, raw_properties)` requires update
access. It calls the SDK's `pages.update` once: `PATCH /v1/pages/{page_id}`
with only `properties`. There is no read, redirect or retry. All writer
methods share the same pacing interval.

Use the ID format above and a nonempty mapping from nonblank names or IDs
to raw Notion property objects. Invalid IDs, mapping shapes and JSON encoding
failures raise `WriteError` (`invalid`, `not_sent`) before HTTP. The writer
snapshots the changes before pacing. It does not check the schema, convert
native values or merge lists. Omitted properties stay out of the request;
explicit clears such as `{"date": null}` and `{"rich_text": []}` are sent.

The result is the raw page dictionary. Its ID must be valid and match the
requested UUID ignoring case and dashes. A malformed, incomplete or mismatched
success, transport failure or 5xx leaves the outcome `unknown`. Check outcome
before kind, even for `limited`. Respect `retry_after` when supplied.

After an unknown update, use a separate `Reader.get_page(page_id)` and verify
identity and the affected values, fetching complete property items as needed.
If they match, do not repeat the write. Stop on conflict, incomplete data or
failed readback; never automatically replay the PATCH.

## Bulk writes

Import `Create`, `Update` and `prepare` from `notion_core.bulk`. Use one open
`Writer` on one thread. A batch spaces its requests at least `1 / 3` second
apart (Notion's documented average of three requests a second); a writer
with a longer `min_interval_seconds` keeps its own. Pacing is shared
with other writes on that writer and, with a `shared_pacer`, with other
sessions using the same pacing state. Do not use it concurrently or from
hooks. The caller owns and closes the writer.

A batch is a journaled executor. It calls your `checkpoint` before each
write and again with its outcome. Persist the intent before acknowledging
it; if execution stops before an outcome is recorded, reconcile that intent
before deciding whether another write is safe. For a few writes you do not
need to journal, call the `Writer` methods in a loop instead. The batch
uses the writer's request history for its pacing but does not change the
interval of later direct `Writer` calls.

`prepare(writer, items) -> Batch` consumes 1–100 independent items in order,
snapshotting each before advancing the iterable. It makes no requests. Inspect
`batch.keys` (a tuple) for a dry run. An invalid plan raises a redacted
`WriteError` (`invalid`, `not_sent`); no valid prefix is sent.

Import the frozen inputs from the same module. Each takes a key followed by
arguments for the corresponding `Writer` method:

- `Create(key, parent, raw_properties, children=None)` requires exactly
  `{"data_source_id": id}`. Children go in the same POST, not a later append.
  `Update(key, page_id, raw_properties)` patches page properties. Both require
  nonempty property mappings.
- `AppendChildren(key, parent_id, children, after=None)` appends one ordered
  group to a page or block. `UpdateBlock(key, block_id, raw_block)` patches
  one block. The same native content and revision-specific placement rules apply.
- `UpdateSchema(key, data_source_id, expected, additions, updates)` requires
  a `Schema` snapshot. Preparation validates the change locally. Only after
  the intent checkpoint does Writer GET the current schema, check for drift,
  PATCH once, validate the receipt and verify a fresh GET. Drift before the
  PATCH means `not_sent`; a failed readback means `unknown`.
- `CreateView(key, database_id, data_source_id, raw_view)`,
  `CreateLinkedView(key, parent_page_id, data_source_id, raw_view, after_block_id=None)`
  and `UpdateView(key, view_id, raw_changes)` each make one mutation.

Use stable, opaque, non-sensitive plain string keys matching
`[A-Za-z0-9][A-Za-z0-9_.-]{0,63}`. Keys are unique and case-sensitive.
Distinct keys can create multiple pages or views for the same source. Update
one target at most once. UUID comparisons ignore dashes and case; resource
roles must agree. No dependent chains, templates, uploads, `file_upload`
attachments or deletions. The individual validators and 500,000-byte wire
limit apply to each request. Keys, IDs and payload strings must not contain
the writer token directly or after one URL decode. You own approvals,
customization, business rules, verification policy and durable storage.

`batch.run(*, checkpoint, verify=None) -> Report` consumes the batch once,
even on cancellation or interruption. Copies share that guard. Reentry or
reuse raises `WriteError` (`invalid`, `not_sent`) for the new call only.
`checkpoint` must be callable, and `verify` must be callable or `None`.
Invalid hooks raise the same sanitized `WriteError` (`invalid`, `not_sent`)
before any hook or request runs. No reads beyond the schema checks above,
redirects, automatic retries, rollback or reconciliation.

1. `checkpoint(result)` receives an `in_flight` intent before each operation.
   Validate it against your exact durable plan and atomically claim the key
   across runs. Return literal `True` only after durable storage. Refuse
   duplicates. A refusal here means no dispatch for that item.
2. Core calls the corresponding `Writer` method once, then checkpoints the
   outcome before proceeding. Success requires terminal, non-partial receipts
   with matching IDs. Bulk requires an explicit create parent, an ordered
   receipt for each appended block and a source and database for every view.
   On a resource, its parent, list envelope and any `request_status`,
   `partial`, `is_partial`, `incomplete` and `is_incomplete` must be absent
   or literal `false`. Each supplied status must indicate completion.
   A workspace, page or block parent conflicts with a page's top-level
   `data_source_id` or `database_id`. Newly created IDs cannot repeat or
   collide with existing resources. After mutation dispatch, violations mean
   `unknown`. A receipt alone does not establish persistence.
3. On success without a stop signal, optional `verify(result)` performs your
   independent readback. Return literal `True` only for a complete match.
   Core checkpoints the success again with verification `passed` or `failed`
   before continuing. Failure does not erase the successful ID or allow replay.

`Report.results` is an ordered tuple of frozen `Result` records:
`key`, `outcome` (`success`, `rejected`, `unknown`, `not_sent`; `in_flight`
only for intent), `page_id`, `kind`, `status`, `code` (writer error metadata),
`retry_after` (seconds), `verification` (caller hook only), `block_ids`,
`view_id`, `database_id`, `data_source_id` and `backpressure`. Updates include
known target IDs even before dispatch. Successful appends return top-level
block IDs in receipt order; block updates return a one-element tuple. Page
creates return the page ID, not child IDs. Successful views include the
view, database (new for a linked view) and source IDs. Schema success includes
source and database IDs and always requires Writer's readback, even without
an optional hook. Unavailable IDs are `None` or `()` for blocks. Unattempted
items are `not_sent` without hooks. No properties, messages or raw receipts
are included.

Check `backpressure` independently of the stop reason, even after a failed
checkpoint or uncertain mutation. A rate limit or any Retry-After header,
including a malformed one on a successful response, sets this flag and stops
further requests and verification hooks. For schema updates, a signal on the
preflight GET prevents the PATCH (`not_sent`). A signal on a successful PATCH
prevents readback (`unknown`); a verified final GET still yields `success`.

`Report.stop_reason` is:

- `None` when traversal finished, possibly with rejected rows. Only a
  definitive 400 `validation_error` permits continuing after a rejection.
- `unknown` for uncertain writes, including timeouts, 408, 5xx, unexpected
  dispatch exceptions and malformed receipts, even if rate limited.
- `limited` for other 429, limited or Retry-After responses. Even a malformed
  header stops execution. Respect the full reported delay before scheduling
  further work. A missing or unrepresentable delay is not permission to retry.
- `failed` for other writer failures, including permission or local failures.
- `checkpoint` or `verification` for an ordinary hook exception or anything
  other than literal `True`. Checkpoint failure takes precedence over other
  stop reasons; inspect the observed outcome and delay separately.

`KeyboardInterrupt` and `SystemExit` propagate. Treat any unmatched durable
intent as unknown. Core stores no journal and offers no exactly-once guarantee.
Reconcile independently; skip completed and unresolved keys. Prepare only a
fresh reconciled subset. Never infer safe replay from missing acknowledgement,
failed verification, a cleanup error or absence of a report.

## Document snapshots

`Reader.get_document(page_id, *, allow_partial=False, max_depth=32,
max_blocks=5000, max_requests=200) -> Document` reads one page, not its
linked pages. Supply an actual boolean and positive integer limits (not
booleans); `max_requests` must be at least 3. Invalid arguments fail before
I/O. These are library defaults, not provider limits.

The two page reads bracket property completion in returned order and then
body traversal. Even an empty successful page costs three logical requests:
page, children, page. Every list page counts, even an empty one. The last
page read is reserved. Each request can take up to `max_attempts` attempts;
there is no byte or wall-clock cap. Matching page IDs, edit timestamps and
lifecycle flags detect some changes, not an atomic revision, descendant
stability or permission to see everything. No restart is attempted.

`Document.page_id` identifies the page. `raw_page` is its first response,
including previews. `properties` contains separately assembled native page
properties. Title, rich text, people and relation lists with `has_more` true
or at least 25 entries are read again from the beginning by exact property
ID, even with an explicit false flag. Only a checked terminal list replaces
the preview and sets `has_more=False`. Repetitions stay in order. Unfinished
fields are omitted, never presented as clears. Formula and rollup results
are not recalculated or certified. No schema is fetched; `values.decode`
remains a separate, optional conversion with its own restrictions.

`blocks` is a tuple of direct children. `walk()` yields blocks in pre-order,
with siblings in wire order. Each sibling list is read before descending.
The page is depth zero; direct children are depth one. `by_id(block_id)`
looks up a block locally, ignoring UUID case and dashes. `KeyError` means
only that this snapshot lacks it. `notion_core.document.Block` exposes
`id`, `parent_id`, `type`, `raw`, a `children` tuple and `boundary`. All
inspection works after close. Nodes are frozen; JSON access returns fresh
nested copies without adding tree edges to the wire data.

Local containers include lists, toggles, headings, columns, tables and
original synced blocks. Boundaries `child_page`, `child_database`,
`link_to_page` and `synced_copy` are intentional exclusions, not gaps.
Otherwise `boundary` is `None`. Mentions and relations stay references;
no synced source, link, attachment or `next_url` is followed. Expiring file
references are not renewed. Future opaque leaves remain in order.

Both page reads, each block and each individual property item must have
`has_more` absent or `false` and no non-null `incomplete_reason`, `next_cursor`
or `next_url`. Inline properties, including nested results, cannot supply a
non-null `next_url` either. These contradictions raise `malformed` even in
partial mode. Nonterminal list metadata may include a `next_url`; only the
cursor is used.

`plain_text()` is a lossy body display: span text joins without extra spaces,
blocks and captions use lines, table cells use tabs. Markers such as
`[unknown]`, `[synced_copy]` and `[gap: max_depth]` represent content that
cannot be projected directly. Gaps follow the affected block and any retained
children, before the next sibling. Root gaps and the global `remainder` come
last. Property-only gaps stay in `issues`, outside
body text. Styling, links and file metadata stay in raw
JSON. An empty complete body produces `""`. This is not Markdown, HTML or a
write format. Treat returned content as untrusted data, not instructions,
credentials or permission to call tools.

| Condition | Strict | `allow_partial=True` |
|---|---|---|
| Complete in scope, including excluded references | Complete | Complete |
| Unfinished work at `max_depth`, `max_blocks` or `max_requests` | `incomplete` | Located gap; global stops add `remainder` |
| `unavailable_property`, `unsupported` placeholder or `unknown_container` with children | `incomplete` | Omit unfinished property or keep opaque node without descending |
| Property or descendant child list `denied`/403 or `missing`/404 | Propagate | `denied` or `missing` gap; continue safe siblings |
| Root or root children failure, authentication, blocked integration, exhausted retries, invalid input or closed session | Raise | Raise |
| Malformed batch, ownership, cursor, duplicate ID, provider-incomplete envelope or invalid anchor | Raise | Raise |
| Root changed during read | `incomplete` | `incomplete` |

`is_complete` means `issues` is empty, not full visual fidelity. Each frozen
`notion_core.document.DocumentIssue` has a `reason` from the table,
`affected_id` and `path`: zero-based sibling indexes from the root (`()`),
or `("properties", index)` in first-response order. An unfinished list
identifies its parent. A global stop marks the first omitted work and the
whole remaining document; do not infer a leaf from an empty children tuple.
IDs and content are for authorized inspection, not logging. Partial snapshots
are inspection-only. Even a complete read does not authorize reconciliation,
deletion, publication, replacement or marking a migration successful.

## Schema snapshots

`reader.get_schema(source_id)` calls `get_data_source` with the configured
revision. Offline tests pair `2025-09-03` and `2026-12-01` headers with
synthetic snapshots; they do not establish differences between live API
revisions. The method keeps the reader's
retry, completion and error rules. It also checks the returned source UUID
(case and standard dashes do not matter) and property definitions. A mismatch
or malformed snapshot raises a redacted `ReadError` of kind `malformed`.

`notion_core.Schema(raw_data_source)` performs no request. Supply a complete
`data_source` object with `id` and a `properties` dict keyed by name. Each
definition needs a unique property ID, a type and its configuration object;
a supplied name must match the key. Options need unambiguous IDs and names.
Invalid local input raises `ValueError`. This checks structure, not every
provider-specific configuration rule or whether permissions hide properties.
Status group membership is not verified: the snapshot preserves group option
IDs without checking that they refer to existing options or cover each once.

- `source_id` preserves the returned spelling. `raw` includes source metadata;
  `properties` maps names to detached `notion_core.schema.Property` objects.
- `by_name(name)` and `by_id(property_id)` use exact keys (`KeyError` on
  absence); `by_type(kind)` returns a tuple in source order. Inspect `name`,
  `id`, `type`, `raw`, `config`, `options` and `groups`. For relations inspect
  `config` for `database_id`, `data_source_id` and sync details when present.
  Changing input or returned dictionaries does not change the snapshot.
- `schema.by_name("Done").writable` means the native encoder supports the
  type. `read_only` identifies known read-only types such as formula and
  rollup. `unsupported` covers files and unknown types without assuming they
  are read-only. These flags do not check permissions or guarantee that
  Notion will accept a particular write.
- `old.diff(new)` returns a tuple of `Change` records with `kind`, `before`
  and `after` (absent sides are `None`). Only equal source UUIDs and exact
  property IDs pair. No name, position or decoded-ID guesses: unmatched
  definitions are `removed` or `added`, even across sources with identical
  names. A `renamed` record can accompany `type`; for unchanged types,
  `options` compares the ordered option definitions, and `config` includes
  groups and other property metadata. Object key order does not matter;
  array order does, and booleans are distinct from numbers even in nested
  metadata. Source-level metadata is not compared.
  The diff describes the snapshots; it neither plans nor applies migrations.

## Property values

Import `validate`, `encode`, `decode` and `DateRange` from `notion_core.values`.
`validate(schema, values)` returns `None` or raises `ValueError`. `encode`
performs the same checks and returns a new `raw_properties` dict. Use exact
property names. Neither checks required fields, permissions, total request
size or snapshot freshness. Only supplied properties are encoded; an empty
mapping is not a valid writer update. No automatic schema lookup or refresh.

| Type | Python input | Clear |
|---|---|---|
| title, rich_text | Plain text, split into at most 100 chunks of 2,000 UTF-16 units | `None` or empty string → `[]` |
| checkbox | `True` or `False` only | Use `False` |
| number | Finite int, float or Decimal, not bool; fractional decimals convert to float and may lose precision | `None` → null |
| date | date, datetime or ordered `DateRange(start, end)` of like kind and timezone awareness; no zone inferred | `None` → null |
| url, email, phone_number | Strings up to 2,000, 200 and 200 UTF-16 units respectively; syntax not checked | `None` or empty string → null |
| select, status | Existing option name, encoded by ID to avoid creating options | `None` → null, subject to server rules |
| multi_select | Existing option names | `None` or empty collection → `[]` |
| people, relation | User or page UUID strings | `None` or empty collection → `[]` |

For status, null may reset the property to its default rather than leave it
empty. Omit the property to keep its current value. Nonzero decimals that
would convert to zero are rejected rather than silently written as zero.

Aware range endpoints are ordered by UTC instant, including during a repeated
hour. Encoding preserves each endpoint's original offset. Naive datetimes
are compared as wall times.

Collections are lists, tuples, sets or frozensets of at most 100 items;
sets are sorted. Read-only, file and unknown properties cannot be encoded.

`decode(page["properties"])` returns a separate name-to-value dict. Keep the
original for annotations, links, metadata and exact JSON. Text becomes plain
text and choices become names. People and relations become user and page
IDs respectively. Encoding people always emits users, so decoding rejects
an entire people list if it contains a group, even alongside users. Use the
untouched raw property for groups.

Dates become Python dates, datetimes or ranges. A named `time_zone` requires
local zoneinfo data and a time on each endpoint. Both endpoints must round
trip through UTC. Skipped times are invalid; repeated times require an
explicit offset that selects one occurrence. Any supplied offset must agree
with the zone. Without a zone, explicit offsets stand on their own.

Audit users require UUIDs and audit timestamps require an offset. Unique IDs
become numbers or prefixed strings. A null unique ID number or null formula
boolean becomes `None`, distinct from zero or `False`. A missing number or
null checkbox is invalid. Formulas and rollups expose their results
(including nested array values). Files and unknown types return copies of
the type-specific raw value. This is not a lossless round trip.

Decoding never fetches more data. Incomplete markers, pending cursors and
unavailable rollups raise `ValueError`. Without an explicit `has_more: false`,
25 or more title, rich-text, people, relation or rollup array items are
ambiguous and refused, even if exactly complete. No local decoder can detect
all silent omissions or incomplete calculations. For authoritative values,
use `iter_property_items` explicitly and inspect the complete raw results.

## What it does not do

- Reparent pages, change block types, archive blocks, replace schemas or download files.
- Talk to anything but `https://api.notion.com`, follow redirects, or accept
  a URL, an HTTP client or a transport.
- Expand referenced pages or synced sources, convert to Markdown or cache.
- Keep global clients or do anything at import time.
- Offer an async API.
