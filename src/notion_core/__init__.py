"""Synchronous Notion reads and writes using the notion-client Python SDK.

The package root exports the read-only API and version. Writes are
available separately in `notion_core.writes`. Modules whose names start
with `_` are internal and may change in any release.
"""

from notion_core._errors import ReadError
from notion_core._reader import Reader, open_reader
from notion_core._requests import RequestCounters, RequestEvent, RequestObserver
from notion_core.document import Document
from notion_core.schema import Schema

__all__ = [
    "Document",
    "ReadError",
    "Reader",
    "RequestCounters",
    "RequestEvent",
    "RequestObserver",
    "Schema",
    "__version__",
    "open_reader",
]

__version__ = "0.3.0"
