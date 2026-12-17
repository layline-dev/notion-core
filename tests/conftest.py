from collections.abc import Iterator

import pytest

from tests import _network


@pytest.fixture(autouse=True)
def network_guard(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Refuse every connection and DNS lookup, whatever library tries it.

    This does not rely on any HTTP library being configured correctly: it
    replaces the socket functions underneath them. The attempt is recorded
    as well as refused, so a test cannot mistake a refused connection for
    the outcome it expected. Any recorded attempt fails the test at
    teardown, and so does an attempt the process-wide guard in
    `tests/_network.py` refused outside a test.
    """
    attempts: list[str] = []
    for owner, attribute, name in _network.TARGETS:
        monkeypatch.setattr(owner, attribute, _network.refusal(name, attempts))
    yield attempts
    if attempts or _network.attempts:
        pytest.fail(f"Network access attempted: {attempts + _network.attempts}")
