"""A read-only, synchronous Notion reader built on the notion-client Python SDK.

Everything public is listed in `__all__`. Modules whose names start with `_`
are internal and may change in any release.
"""

from notion_core._errors import ReadError
from notion_core._reader import Reader, open_reader

__all__ = ["ReadError", "Reader", "__version__", "open_reader"]

__version__ = "0.1.0"
