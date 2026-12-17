import subprocess
import sys
from importlib import resources
from pathlib import Path

import notion_core

ROOT = Path(__file__).resolve().parents[1]


def test_the_version_is_a_string() -> None:
    assert isinstance(notion_core.__version__, str)


def test_ships_type_information() -> None:
    assert resources.files("notion_core").joinpath("py.typed").is_file()


def test_importing_pulls_in_no_django_and_opens_no_connection() -> None:
    # A fresh interpreter, so modules other tests imported don't count. It
    # does not inherit this process's guard, so it installs its own (by
    # importing the tests package) before importing notion_core.
    script = (
        "import sys\n"
        "import tests\n"
        "from tests import _network\n"
        "assert _network.imported_before_guard is False\n"
        "import notion_core\n"
        "loaded = sorted(m for m in sys.modules if m.split('.')[0] == 'django')\n"
        "assert not loaded, loaded\n"
        "assert not _network.attempts, _network.attempts\n"
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr
