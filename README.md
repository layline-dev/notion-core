# notion-core

notion-core is a synchronous Python library for reading and writing Notion data.

It wraps the community-maintained
[notion-client](https://github.com/ramnes/notion-sdk-py) SDK and adds what a
reliable read needs: automatic pagination, checks on response types,
pagination and completion markers, opt-in retries with backoff, request
pacing, and one exception type with a stable `kind`. Raw methods return
Notion's JSON as plain dicts. Schema inspection and conversion are opt-in.

A separate writer creates pages and databases, creates and updates views,
updates properties, appends and edits native blocks, uploads and attaches
files, and trashes or restores pages without retries.

Use notion-client directly when you need async calls, your own HTTP client
or transport, a base URL other than `api.notion.com`, writes or endpoints
this library does not cover, or schema and view changes outside the
supported subsets described below. The two can share a token.

## Install

```console
python -m pip install notion-core
```

Python 3.11 or later. The only runtime dependencies are notion-client and
httpx.

### Upgrading from 0.2.0

Existing calls still work. `Reader.get_page()` and `Reader.query_pages()`
add the optional keyword-only argument `filter_properties=None`. Omitting it
keeps raw, unprojected reads. The default `Notion-Version` is still `2025-09-03`.

Two completeness checks can now reject data that 0.2.0 accepted:

- Even without property selection, `query_pages()`, `iter_block_children()`
  and paginated `iter_property_items()` check every returned item of every
  batch, and the final batch and any property descriptor, before yielding
  that batch. Contradictory pagination
  or partial flags raise `ReadError` with kind `malformed`; an explicit
  `request_status.type` of `incomplete` raises `ReadError` with kind `incomplete`.
  Exhaust the iterator before acting on earlier results.
- `values.decode()` raises `ValueError` for any non-null `next_url`, even an
  empty string or `False`, on a property or nested rollup result. Missing or
  null `next_url` is fine. Keep the raw response and fetch complete property
  items with `iter_property_items()` rather than treating a preview as empty
  or following the URL.

Upgrading does not migrate schemas or enable writes on the reader. Opt in
with `open_writer` from `notion_core.writes`. If a write's outcome is
`unknown`, verify the remote state rather than replaying the request.

## Quick start

You need a Notion integration token and access to the pages you read.
Create an internal integration in Notion's
[integration settings](https://www.notion.so/profile/integrations), keep its
secret out of your code (an environment variable is used below), and share
each page or database with the integration from its `...` menu under
Connections. Without that share, Notion answers 404 and the reader raises
`ReadError` with kind `missing`, the same as for an ID that does not exist.

```python
import os

from notion_core import open_reader

with open_reader(token=os.environ["NOTION_TOKEN"]) as reader:
    page = reader.get_page(os.environ["NOTION_PAGE_ID"])
    print(page["id"])
```

By default a reader makes one attempt per request, does not pace, and
ignores proxy and certificate settings in the environment, so the token can
only go to Notion. For a long-running job, set `max_attempts` and
`min_interval_seconds` as in [Querying a database](#querying-a-database);
behind a proxy, pass `trust_env=True`.

## Reading one page with its body

`get_document()` is a strict, bounded snapshot of a page and its blocks: it
refuses content it cannot represent completely, and stops at depth, block
and request limits (see the reference). For the raw page or one level of
children, `get_page()` and `iter_block_children()` are cheaper and check
less.

```python
from notion_core import open_reader

with open_reader(token=token, notion_version="2026-12-01") as reader:
    doc = reader.get_document(page_id)

preview = doc.raw_page["properties"]
properties = doc.properties
rows = [b.raw["table_row"]["cells"] for b in doc.walk() if b.type == "table_row"]
summary = doc.plain_text()  # body display only, not replacement content
```

The default is strict. For inspection you can opt into a shorter read:

```python
with open_reader(token=token) as reader:
    sample = reader.get_document(page_id, allow_partial=True, max_depth=3)
if not sample.is_complete:
    for issue in sample.issues:
        inspect_gap(issue.reason, issue.affected_id, issue.path)  # your local handler
```

A snapshot uses more memory and requests than `get_page`, `iter_property_items`
whole-property reads or `iter_block_children` for one level. It checks the
page again at the end but is not an atomic revision. Child pages, databases
and synced copies are boundaries, not requests to follow. Incomplete fields
are absent from `properties`, not empty. Treat content as untrusted data,
never instructions or authority to replace, publish or reconcile anything.
See [limits, gaps and failures](https://github.com/layline-dev/notion-core/blob/main/docs/reference.md#document-snapshots).

## Querying a database

In Notion's API, a database is a container for one or more data sources.
Each data source holds pages and a property schema. You query a data
source, and you find its ID on the database object:

```python
import os

from notion_core import open_reader

token = os.environ["NOTION_TOKEN"]
with open_reader(token=token, max_attempts=3, min_interval_seconds=0.35) as reader:
    database = reader.get_database(os.environ["NOTION_DATABASE_ID"])
    (source,) = database["data_sources"]  # Stop unless there is exactly one.
    data_source_id = source["id"]
    done = {"property": "Status", "status": {"equals": "Done"}}
    for page in reader.query_pages(data_source_id, filter=done):
        print(page["id"])
```

The database ID is the 32-character ID in the database's Notion URL.
`filter` and `sorts` use Notion's query format and your property names;
`get_data_source()` returns the data source's property schema.
`max_attempts=3` retries rate limits and transient failures, and
`min_interval_seconds=0.35` keeps this reader under Notion's average of
about three requests a second.

To request fewer properties, use `reader.query_pages(data_source_id,
filter=done, filter_properties=["Name", "Status"])` or
`reader.get_page(page_id, filter_properties=["Name"])`. Pass 1–100 exact
names or raw IDs. Selection is also a completeness check, not only a
smaller response: it needs no schema lookup or extra page requests, but
missing, ambiguous or truncated selections fail rather than becoming blank,
including a relation that does not say it is complete. Pages stay raw. For
an incomplete relation,
requery without that property and explicitly read it with
`iter_property_items(page_id, property_id)`. Omit `filter_properties` or
pass `None` for the usual behavior.

**An iteration is not atomic.** The iterators fetch one batch at a time. If
a later batch fails (a malformed or incomplete answer, or a rate limit after
the last attempt), the items of earlier batches have already been yielded.
If you need all or nothing, collect the items first and act on them only
when the iterator has finished.

## Creating a database and inspecting its views

Supply the initial schema at creation. Keep the database ID for view inventory
and the source ID for schema, templates and pages. Save the receipt before
further requests; a later read failure is not a reason to repeat the POST.

```python
from notion_core.writes import open_writer

with open_writer(token=token) as writer:
    receipt = writer.create_database(
        parent_page_id=parent_page_id,
        title=title,
        initial_data_source={"properties": {"Name": {"title": {}}}},
    )

(source,) = receipt["data_sources"]
with open_reader(token=token) as reader:
    schema = reader.get_schema(source["id"])
    templates = list(reader.iter_templates(source["id"]))
    refs = list(reader.iter_views(receipt["id"]))
    views = [reader.get_view(ref["id"]) for ref in refs]
```

For a [targeted schema update](https://github.com/layline-dev/notion-core/blob/main/docs/reference.md#targeted-schema-updates),
pass the complete snapshot and an explicit change. For example, to add a
fresh text property:

```python
with open_writer(token=token) as writer:
    schema = writer.update_schema(
        source["id"],
        expected=schema,
        additions={"Notes": {"rich_text": {}}},
        updates={},
    )
```

The writer checks for drift, sends one PATCH and verifies a fresh readback.
This is not atomic. Reconcile an unknown outcome before planning another change.

`update_schema()` makes only the changes it can verify: adding rich text,
plain number, select and formula properties, reciprocal relations and sum
rollups, renaming or describing rich text properties, and editing Status
options.
For anything else, such as deleting or retyping a property or editing select
options, use notion-client's `data_sources.update`. The
[reference](https://github.com/layline-dev/notion-core/blob/main/docs/reference.md#targeted-schema-updates)
lists the exact shapes.

To show an existing source on another page, `Writer.create_linked_view()`
creates a new linked database and view in one request. It appends by default
or places the database after `after_block_id`. See [linked views](https://github.com/layline-dev/notion-core/blob/main/docs/reference.md#linked-views)
for the checks and journal needed to reconcile an uncertain write.

Check the source's parent, view parent and source, and property IDs before
writing. Reuse a matching initial table rather than creating a duplicate.
View writes support table, board and timeline layouts; use notion-client's
views API for other layouts. Renaming a view needs no configuration. If you
supply one, boards require
`group_by`, tables may include it, and timelines require `date_property_id`
instead. For example, given a verified table ID and an explicitly chosen
template ID:

```python
with open_writer(token=token) as writer:
    updated = writer.update_view(table_id, raw_changes={"name": table_name})
    created = writer.create_page(
        parent={"data_source_id": source["id"]},
        raw_properties={},
        template_id=template_id,
    )
```

Choose a template or initial children, never both. A template-created page can
be blank while Notion applies the template. Check it later; don't recreate it.
See the [provisioning reference](https://github.com/layline-dev/notion-core/blob/main/docs/reference.md#provisioning) for limits.

## Working with property values

Fetch a snapshot once, or build `Schema(saved_data_source)` offline. For a
source with a checkbox and a date, the following prepares a partial update:

```python
from notion_core import Schema, values

schema = reader.get_schema(source_id)
previous = Schema(saved_data_source)
changes = previous.diff(schema)
checkboxes = schema.by_type("checkbox")
raw = values.encode(schema, {"Done": False, "Due": None})
# Only an explicit writer call sends the update:
updated = writer.update_page_properties(page_id, raw_properties=raw)
plain = values.decode(updated["properties"])
```

`encode` checks supplied names and values; omitted properties stay omitted.
For status, `None` sends null, which may reset the status to its default.
Use `values.validate(schema, changes_to_check)` for a check alone. Neither
conversion reads from Notion. Keep the raw page: decoding flattens formatting
and refuses potentially truncated previews. A decoding failure after a write
is not a reason to repeat it. See the [property reference](https://github.com/layline-dev/notion-core/blob/main/docs/reference.md#property-values).

## Creating a page

The separate `notion_core.writes` module requires insert access to the
parent. Each valid call makes one POST. There is no schema lookup, redirect
or automatic retry. The result is the raw page dictionary.

```python
import os

from notion_core.writes import open_writer

with open_writer(token=os.environ["NOTION_TOKEN"]) as writer:
    created = writer.create_page(
        parent={"page_id": os.environ["NOTION_PAGE_ID"]},
        raw_properties={"title": {"title": [{"text": {"content": "Notes"}}]}},
    )
```

For a data source with a title property named `Name`, use this call instead:

```python
with open_writer(token=os.environ["NOTION_TOKEN"]) as writer:
    created = writer.create_page(
        parent={"data_source_id": os.environ["NOTION_DATA_SOURCE_ID"]},
        raw_properties={"Name": {"title": [{"text": {"content": "Notes"}}]}},
    )
```

Supply exactly one parent ID and a mapping of property names or IDs to
Notion property objects. The writer checks shape and JSON encoding, not
schema compatibility. `notion_version` (default `2025-09-03`),
`timeout_seconds` and `min_interval_seconds` work as for the reader.
Environment proxies are disabled. Use one writer per thread; `close()` is
idempotent.

## Native content

```python
from notion_core import blocks

children = [
    blocks.heading("Notes"),
    blocks.paragraph(
        [
            blocks.text("See "),
            blocks.text("details", bold=True, link="https://example.org"),
        ]
    ),
]
with open_writer(token=os.environ["NOTION_TOKEN"]) as writer:
    receipt = writer.append_children(page_id, children=children)
    block_id = receipt["results"][0]["id"]
    writer.update_block(
        block_id, raw_block={"heading_2": {"rich_text": [blocks.text("Summary")]}}
    )
```

For a new page pass `children=children` to `create_page` instead. These
calls never split content or retry. To trash or restore a page use
`writer.set_page_in_trash(page_id, in_trash=True)` or `False`. After an
uncertain write reconcile separately with `reader.get_block(block_id)`,
`iter_block_children` or `get_page`; never automatically replay a mutation.
See [native content limits and positioning](https://github.com/layline-dev/notion-core/blob/main/docs/reference.md#native-content).

## Uploading and attaching a file

Pass an open binary stream. You own it; the writer reads from its current
position and leaves it open. For a non-seekable stream supply the exact
remaining byte count as `size=`.

```python
import os

from notion_core import media
from notion_core.writes import open_writer

with open_writer(token=os.environ["NOTION_TOKEN"]) as writer:
    upload = writer.upload_file(
        stream, filename="overview.png", content_type="image/png"
    )
    image = media.image_block(upload, caption="Project overview")
    writer.append_children(page_id, children=[image])
```

Uploading alone does not attach anything. Attach within one hour. Instead
of an image block, use `media.file_block(upload)` for a file block, or
choose one of these page updates inside the writer context:

```python
writer.update_page_cover(page_id, cover=media.page_cover(upload))
# Or replace the entire Files list:
writer.update_page_properties(
    page_id,
    raw_properties={"Files": {"files": [media.files_entry(upload, name="Overview")]}},
)
```

After an interruption check `WriteError.stage` and `upload_id` before
acting. Never automatically repeat the upload or attachment. See
[upload limits, expiry and recovery](https://github.com/layline-dev/notion-core/blob/main/docs/reference.md#file-uploads).

## Updating page properties

With update access, supply only the properties to change:

```python
with open_writer(token=os.environ["NOTION_TOKEN"]) as writer:
    updated = writer.update_page_properties(
        os.environ["NOTION_PAGE_ID"],
        raw_properties={"Done": {"checkbox": True}, "Due": {"date": None}},
    )
```

This sends one PATCH and returns the raw page dictionary. An empty change
mapping is invalid. Omitted properties are untouched, `None` above clears
`Due`, and lists are sent as supplied, not merged. There are no hidden
reads, redirects or retries.

## Preparing a batch offline

The optional `notion_core.bulk` module is for automation that must not
lose track of a write: it checks up to 100 independent operations before
the first request, then attempts each write at most once, calling a
checkpoint you provide before the attempt and again with its outcome. For a
handful of writes you do not need to
journal, a plain loop of `Writer` calls is simpler. A batch can mix page
creates (including children), property updates, block appends and updates,
schema updates, and normal or linked view creation and view updates. It
spaces its own requests at least a third of a second apart without
changing the writer's interval for later direct calls. This example opens
a writer with a synthetic token and makes no requests:

```python
from notion_core.bulk import Create, Update, prepare
from notion_core.writes import open_writer

parent = {"data_source_id": "00000000-0000-4000-8000-000000000001"}
page_id = "00000000-0000-4000-8000-000000000002"
changes = {"Done": {"checkbox": True}}
with open_writer(token="offline-" + "example") as writer:
    batch = prepare(
        writer, [Create("a", parent, changes), Update("b", page_id, changes)]
    )
    assert batch.keys == ("a", "b")
```

For actual writes, use an authorized writer and call `batch.run(checkpoint=save)`
inside its context. `save` must durably claim each intent and record each outcome,
returning literal `True` only after persistence. Never blindly repeat a batch.
See [bulk writes](https://github.com/layline-dev/notion-core/blob/main/docs/reference.md#bulk-writes) for verification, stop reasons
and recovery. Core has no journal and cannot guarantee exactly-once delivery.

## Write failures

Catch `WriteError` from `notion_core.writes` and check `outcome` first:

- `not_sent`: this step failed locally, before sending. Previous steps of a
  multipart upload may already have succeeded.
- `rejected`: Notion refused the request. For `kind == "limited"`, defer
  work and respect `retry_after` (seconds, if supplied).
- `unknown`: the write may have succeeded, even for `transient` or `limited`
  failures. Reconcile before another create. For updates, read the page
  separately with a reader and compare the affected properties. Stop if the
  result conflicts or is incomplete. Never automatically replay a write,
  including after a `cleanup` failure.

`WriteError` attributes:

| Attribute | Value |
|---|---|
| `outcome` | `not_sent`, `rejected` or `unknown`; check it first |
| `kind` | As for reads, plus `cleanup` for a failure while closing the writer |
| `status`, `code` | HTTP status and documented error code, or `None` |
| `retry_after` | Seconds Notion asked to wait, or `None` |
| `stage` | For uploads and attachments: `validate`, `read`, `create`, `send`, `complete` or `attach`; otherwise `None` |
| `upload_id`, `part_number` | For uploads, when known, otherwise `None` |

`str(error)` is a short fixed sentence. Errors omit provider messages and
property data, so branch on the attributes, never on the text.

## Handling read errors

Ordinary read failures raise `ReadError`. Its `kind` says what happened:

```python
from notion_core import ReadError

try:
    page = reader.get_page(page_id)
except ReadError as error:
    if error.kind not in ("limited", "transient"):
        raise
    schedule_retry(after=error.retry_after)  # seconds Notion asked for, or None
```

| `kind` | Meaning | Retried |
|---|---|---|
| `limited` | Notion is rate limiting (429, 529), or a shared cooldown is longer than shared pacing waits | Up to `max_attempts`, if Notion answered |
| `transient` | A 409 or 5xx, a timeout, a dropped connection, or a successful response that is not JSON | Up to `max_attempts` |
| `blocked` | Notion is blocking this integration | No |
| `denied` | The token is invalid or lacks access (401, 403) | No |
| `missing` | No such object, or it is not shared with the integration (404) | No |
| `invalid` | An argument was refused before sending, or a 400 `validation_error` | No |
| `malformed` | Notion's answer did not have the expected shape | No |
| `incomplete` | Notion marked its answer incomplete | No |
| `closed` | The reader was used after it was closed | No |
| `fatal` | Anything else, such as a redirect or a failure to set up | No |

`ReadError` also has `status` (HTTP status or `None`), `code` (Notion's
documented error code, such as `object_not_found`, or `None`) and
`retry_after` (seconds Notion asked to wait, or `None`). It can be pickled.

## Reader methods

| Method | Returns |
|---|---|
| `get_database(database_id)` | The database object |
| `iter_templates(data_source_id)` | Template metadata, without selecting a default |
| `iter_views(database_id)` | View references, without expansion |
| `get_view(view_id)` | One view, possibly partial |
| `get_data_source(data_source_id)` | The data source object, with its property schema |
| `get_schema(source_id)` | A checked `Schema` snapshot of one data source |
| `get_page(page_id, *, filter_properties=None)` | The raw page object, optionally checking selected properties |
| `get_block(block_id)` | A single block with matching identity |
| `get_file_upload(upload_id)` | Raw upload state with matching identity, not an attachment |
| `get_document(page_id, *, allow_partial=False, max_depth=32, max_blocks=5000, max_requests=200)` | One detached `Document` with native properties and nested blocks |
| `query_pages(data_source_id, *, filter=None, sorts=None, filter_properties=None)` | An iterator over matching pages. Query arguments are copied when you call it |
| `iter_block_children(block_id, *, page_size=100)` | An iterator over the direct children of a block or page. It does not recurse |
| `iter_property_items(page_id, property_id)` | An iterator over every item of one page property, for relation, people and rich-text properties longer than the 25 items a page object holds |

The iterators are lazy and follow every cursor. Once the reader is closed,
advancing one raises `ReadError` (`closed`). Use one reader per thread.

## Options

`open_reader()` takes keyword arguments only and checks them all first.

| Argument | Default | |
|---|---|---|
| `token` | required | The integration's secret. It is sent to `api.notion.com` only |
| `notion_version` | `"2025-09-03"` | The `Notion-Version` header. It must support data sources |
| `timeout_seconds` | `30` | Limit for each phase of a request (connect, send, wait for the answer) |
| `max_attempts` | `1` | Attempts per request, counting the first. Only `limited` and `transient` are retried; a `Retry-After` over 30 seconds is not waited for, and the error carries it |
| `min_interval_seconds` | `0` | Least time between two requests on this reader, retries included |
| `trust_env` | `False` | Let httpx read proxy and certificate settings from the environment |
| `on_request` | `None` | Called with a `RequestEvent` after each attempt |
| `request_budget` | `None` | The most attempts this session may make |
| `shared_pacer` | `None` | A `SharedPacer` that paces this session together with other processes |

`open_writer()` takes `on_request`, `request_budget` and `shared_pacer` too.
Without them, nothing changes.

## Watching, limiting and sharing requests

Each attempt (one SDK call, normally one HTTP request) can be reported, and
every session counts its attempts:

```python
from notion_core import open_reader


def record(event):
    # event.endpoint ("pages.retrieve"), method, status, duration_seconds,
    # attempt, rate_limited, retry_after. No URL, ID, body, header or token.
    metrics.observe(event.endpoint, event.status, event.duration_seconds)


with open_reader(token=token, on_request=record, request_budget=50) as reader:
    reader.get_page(page_id)
    print(reader.counters.attempts, reader.counters.rate_limited)
```

An exception raised by the callback is dropped and counted in
`counters.observer_errors`; it never changes the request's outcome. Once the
budget is used, a read raises `ReadError` (`fatal`) and a write raises
`WriteError` (`fatal`, `not_sent`) without sending anything.

`open_session()` in `notion_core.writes` opens a reader and a writer over one
connection, with one pacing clock, budget and set of counters. Writes stay
single-attempt:

```python
from notion_core.writes import open_session

with open_session(token=token, max_attempts=3, min_interval_seconds=0.35) as session:
    page = session.reader.get_page(page_id)
    session.writer.update_page_properties(page_id, raw_properties=changes)
```

To pace separate processes on one machine together, give each the same
`SharedPacer` settings. The directory must be private to one OS user:

```python
from notion_core.pacing import SharedPacer

pacer = SharedPacer(private_directory, alias="main", interval_seconds=0.35)
with open_reader(token=token, shared_pacer=pacer) as reader:
    ...
```

Their turns are then granted at least `interval_seconds` apart, which bounds
their average request rate, and a `Retry-After` one of them receives delays
the others' later turns. Only grants are spaced: a granted request is sent
without a further check, so a process delayed between its grant and its
send can send close to another, and a request already granted when another
process records a cooldown is still sent. Processes running as
different OS users cannot share pacing, by design, and shared pacing needs
POSIX file permissions: on Windows, `SharedPacer` raises
`NotImplementedError`. See the
[reference](https://github.com/layline-dev/notion-core/blob/main/docs/reference.md#request-events-counters-and-budget)
for the details.

## Security and logging

The reader does not include the token in its own error messages or log
records, and does not copy the text of Notion's error messages into them.
It refuses IDs, property selectors and pagination cursors containing the
token literally or after one percent-decoding pass. Selectors appear in
URLs and may be logged by httpx or proxies. Query filters and the content Notion
returns are application data and are not inspected. Requests go to
`https://api.notion.com` only; redirects are not followed.

Retries are logged at `INFO` on the `notion_core` logger. The SDK's own log
is discarded. httpx and httpcore log through your application's logging
configuration, which this package does not change. The detailed rules are
in the [reference](https://github.com/layline-dev/notion-core/blob/main/docs/reference.md).

## Compatibility and versioning

Python 3.11 to 3.14, notion-client 3.1 and later 3.x, httpx 0.28.1 and later
0.x. The public API includes:

- `open_reader`, `Reader` (as a type), `ReadError`, `Schema`, `Document`,
  `RequestEvent`, `RequestCounters`, `RequestObserver` and `__version__` at
  the package root;
- `Block` and `DocumentIssue` in `notion_core.document`;
- `Property` and `Change` in `notion_core.schema`;
- `validate`, `encode`, `decode` and `DateRange` in `notion_core.values`;
- `Content`, `text`, `paragraph`, `heading`, `bulleted_item`, `numbered_item`,
  `to_do`, `quote` and `divider` in `notion_core.blocks`;
- `UploadReference`, `image_block`, `file_block`, `files_entry` and `page_cover`
  in `notion_core.media`;
- `open_writer`, `Writer` (as a type), `WriteError`, `open_session`,
  `Session` (as a type) and `UploadStream` in `notion_core.writes`;
- `SharedPacer` in `notion_core.pacing`;
- `prepare`, `Batch`, `Result`, `Report`, `Operation`, `Create`, `Update`,
  `AppendChildren`, `UpdateBlock`, `UpdateSchema`, `CreateView`,
  `CreateLinkedView` and `UpdateView` in `notion_core.bulk`.

Each public module lists these names in `__all__`. Build readers, writers
and sessions with the `open_*` functions, not their constructors. JSON in
and out stays `dict[str, Any]`: the package checks the shapes it relies
on, but does not type every Notion field. Modules starting with `_` are
internal. Before 1.0 a minor
release may change it, with a `DeprecationWarning` for one minor release
where possible
([changelog](https://github.com/layline-dev/notion-core/blob/main/CHANGELOG.md)).

## Security reports, contributing, license

[SECURITY.md](https://github.com/layline-dev/notion-core/blob/main/SECURITY.md)
says how to report a vulnerability privately, and
[CONTRIBUTING.md](https://github.com/layline-dev/notion-core/blob/main/CONTRIBUTING.md)
how to contribute. BSD 3-Clause
([LICENSE](https://github.com/layline-dev/notion-core/blob/main/LICENSE));
parts are adapted from
[django-notion-sync](https://github.com/layline-dev/django-notion-sync)
under the MIT License
([NOTICE](https://github.com/layline-dev/notion-core/blob/main/NOTICE)).
