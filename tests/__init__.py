"""Tests for notion-core.

Importing this package refuses network access for the rest of the process,
before any conftest or test module imports notion_core.
"""

from tests import _network

_network.install()
