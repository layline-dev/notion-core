"""Synchronous Notion reads and page creation using the notion-client Python SDK.

The package root exports the read-only API and version. Page creation is
available separately in `notion_core.writes`. Modules whose names start
with `_` are internal and may change in any release.
"""

from notion_core._errors import ReadError
from notion_core._reader import Reader, open_reader
from notion_core.document import Document
from notion_core.schema import Schema

__all__ = ["Document", "ReadError", "Reader", "Schema", "__version__", "open_reader"]

__version__ = "0.1.0"
