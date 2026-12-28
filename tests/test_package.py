import importlib
import subprocess
import sys
from importlib import metadata, resources
from typing import get_type_hints

import pytest

import notion_core
from notion_core import writes


def test_type_hints_of_the_session_classes_resolve() -> None:
    # Inherited annotations of the private base classes must resolve too.
    for cls in (notion_core.Reader, writes.Writer, writes.Session):
        assert get_type_hints(cls) is not None, cls.__name__


@pytest.mark.parametrize(
    "first",
    [
        "notion_core",
        "notion_core._sending",
        "notion_core._reader",
        "notion_core._structure_writes",
        "notion_core.writes",
        "notion_core.bulk",
    ],
)
def test_any_module_can_be_imported_first(first: str) -> None:
    # `_reader` and `_sending` import each other; no import order may break.
    code = (
        f"import {first}\n"
        "from typing import get_type_hints\n"
        "import notion_core\n"
        "from notion_core import writes\n"
        "get_type_hints(notion_core.Reader)\n"
        "get_type_hints(writes.Writer)\n"
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


def test_public_names() -> None:
    assert sorted(notion_core.__all__) == [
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
    for name in notion_core.__all__:
        assert getattr(notion_core, name) is not None


PUBLIC_MODULES = {
    "blocks": [
        "Content",
        "bulleted_item",
        "divider",
        "heading",
        "numbered_item",
        "paragraph",
        "quote",
        "text",
        "to_do",
    ],
    "bulk": [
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
    ],
    "document": ["Block", "Document", "DocumentIssue"],
    "media": [
        "UploadReference",
        "file_block",
        "files_entry",
        "image_block",
        "page_cover",
    ],
    "pacing": ["SharedPacer"],
    "schema": ["Change", "Property", "Schema"],
    "values": ["DateRange", "decode", "encode", "validate"],
}


def test_every_public_module_lists_its_names() -> None:
    for name, expected in PUBLIC_MODULES.items():
        module = importlib.import_module(f"notion_core.{name}")
        assert sorted(module.__all__) == expected, name
        for exported in module.__all__:
            assert getattr(module, exported) is not None, f"{name}.{exported}"


def test_reader_contract() -> None:
    assert {n for n in dir(notion_core.Reader) if not n.startswith("_")} == {
        "counters",
        "get_database",
        "get_data_source",
        "get_schema",
        "get_page",
        "get_block",
        "get_document",
        "get_file_upload",
        "query_pages",
        "iter_property_items",
        "iter_block_children",
        "iter_templates",
        "iter_views",
        "get_view",
        "close",
    }


def test_candidate_version() -> None:
    assert notion_core.__version__ == "0.3.0"


def test_version_matches_the_installed_metadata() -> None:
    assert metadata.version("notion-core") == "0.3.0"
    assert notion_core.__version__ == metadata.version("notion-core")


def test_ships_type_information() -> None:
    assert resources.files("notion_core").joinpath("py.typed").is_file()


# Run in a fresh interpreter, so modules other tests imported don't count.
# It has its own guard, installed before notion_core is imported.
IMPORT_CHECK = """
import socket, sys
assert "notion_core" not in sys.modules, "notion_core imported before the guard"
tried = []
def refuse(*args, **kwargs):
    tried.append(args)
    raise OSError("blocked")
socket.socket.connect = socket.socket.connect_ex = refuse
socket.create_connection = socket.getaddrinfo = refuse
import notion_core
from notion_core.document import Block, Document, DocumentIssue
assert notion_core.Document is Document
assert "notion_core.writes" not in sys.modules
assert "notion_core.bulk" not in sys.modules
assert "notion_core._bulk_operations" not in sys.modules
from notion_core import media
assert sorted(media.__all__) == [
    "UploadReference", "file_block", "files_entry", "image_block", "page_cover"
]
assert "notion_core.writes" not in sys.modules
loaded = sorted(m for m in sys.modules if m.split(".")[0] in {"django", "wagtail"})
assert not loaded, loaded
assert not tried, tried
"""


def test_importing_pulls_in_no_django_and_opens_no_connection() -> None:
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", IMPORT_CHECK],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
