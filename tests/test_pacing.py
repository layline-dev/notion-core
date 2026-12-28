"""Shared pacing between sessions and processes, at the mocked HTTP boundary."""

import multiprocessing
import os
import runpy
import sqlite3
import stat
import sys
import threading
import time
from contextlib import ExitStack, closing
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

# Imported for its side effect in spawned workers: the network guard.
from tests import conftest

# isort: split
import httpx

from notion_core import ReadError, _reader, open_reader, pacing
from notion_core.pacing import SharedPacer
from notion_core.writes import WriteError, open_writer
from tests.fake_notion import (
    PAGE_ID,
    PROVIDER_TEXT,
    TOKEN,
    FakeClock,
    FakeNotion,
    error,
    ok,
    page,
)

PATH = f"/v1/pages/{PAGE_ID}"
ALIAS = "synthetic-one"
PARENT = {"page_id": PAGE_ID}
WALL_OFFSET = 1_700_000_000.0


def limited(delay: str) -> httpx.Response:
    return error(429, "rate_limited", headers={"Retry-After": delay})


def pacer_for(directory: Path, clock: FakeClock, **options: Any) -> SharedPacer:
    options.setdefault("alias", ALIAS)
    options.setdefault("interval_seconds", 0.5)
    pacer = SharedPacer(directory, **options)
    # Wall time that moves only when the fake clock sleeps.
    pacer._clock = lambda: WALL_OFFSET + clock.now_monotonic
    return pacer


@pytest.fixture(autouse=True)
def wire(notion: FakeNotion, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = clock.runtime(httpx.MockTransport(notion.handler))
    monkeypatch.setattr(_reader, "_runtime", lambda: runtime)


@pytest.fixture
def private(tmp_path: Path) -> Path:
    tmp_path.chmod(0o700)
    return tmp_path


@pytest.fixture
def shared(private: Path, clock: FakeClock) -> SharedPacer:
    return pacer_for(private, clock)


def state_file(directory: Path) -> Path:
    return directory / pacing.FILENAME


@pytest.mark.parametrize("enabled", [False, True])
def test_sessions_share_the_grant_interval(
    make_reader, notion, clock, private, enabled
):
    # Without delays between grant and send, sends follow the grants.
    starts: list[float] = []

    def record(request: httpx.Request) -> httpx.Response:
        starts.append(clock.now_monotonic)
        return ok(page())

    notion.add("GET", PATH, record, record, record)
    for _ in range(3):
        pacer = pacer_for(private, clock) if enabled else None
        make_reader(shared_pacer=pacer).get_page(PAGE_ID)
    assert [b - a for a, b in zip(starts, starts[1:], strict=False)] == (
        [0.5, 0.5] if enabled else [0, 0]
    )
    assert state_file(private).exists() == enabled


def test_a_retry_after_seen_by_one_session_delays_the_others(
    make_reader, notion, clock, private
):
    notion.add("GET", PATH, limited("4"), ok(page()), ok(page()))
    first = make_reader(shared_pacer=pacer_for(private, clock))
    with pytest.raises(ReadError) as caught:
        first.get_page(PAGE_ID)
    assert caught.value.retry_after == 4
    # Another alias is another budget and does not wait.
    make_reader(shared_pacer=pacer_for(private, clock, alias="other")).get_page(PAGE_ID)
    assert clock.sleeps == []
    other = make_reader(shared_pacer=pacer_for(private, clock))
    other.get_page(PAGE_ID)
    assert clock.sleeps == [4]
    assert other.counters.waited_seconds == 4
    assert len(notion.requests) == 3


def test_read_retries_respect_the_session_interval_and_cooldown(
    make_reader, notion, clock, shared
):
    notion.add("GET", PATH, limited("0"), limited("2"), ok(page()))
    reader = make_reader(shared_pacer=shared, max_attempts=3, min_interval_seconds=1)
    assert reader.get_page(PAGE_ID) == page()
    # Retry-After 0, then the session interval; Retry-After 2 already covers it.
    assert clock.sleeps == [0, 1, 2]
    assert reader.counters.attempts == 3 and reader.counters.rate_limited == 2


def test_a_write_that_waits_is_sent_once(make_reader, notion, clock, shared, private):
    notion.add("GET", PATH, limited("3"))
    notion.add("POST", "/v1/pages", ok(page()))
    with pytest.raises(ReadError):
        make_reader(shared_pacer=shared).get_page(PAGE_ID)
    with open_writer(token=TOKEN, shared_pacer=pacer_for(private, clock)) as writer:
        assert writer.create_page(parent=PARENT, raw_properties={}) == page()
        assert writer.counters.waited_seconds == 3
    assert clock.sleeps == [3]
    assert [r.method for r in notion.requests] == ["GET", "POST"]


def test_a_rate_limited_write_is_shared_and_not_replayed(
    make_reader, notion, clock, shared, private
):
    notion.add("POST", "/v1/pages", limited("3.50"))
    notion.add("GET", PATH, ok(page()))
    with open_writer(token=TOKEN, shared_pacer=shared) as writer:
        with pytest.raises(WriteError) as caught:
            writer.create_page(parent=PARENT, raw_properties={})
    assert caught.value.outcome == "rejected" and caught.value.retry_after == 3.5
    assert not clock.sleeps and len(notion.requests) == 1
    make_reader(shared_pacer=pacer_for(private, clock)).get_page(PAGE_ID)
    assert clock.sleeps == [3.5]
    data = state_file(private).read_bytes()
    for text in (ALIAS, TOKEN, PAGE_ID, PROVIDER_TEXT, "Retry-After", "3.50"):
        assert text.encode() not in data


@pytest.mark.parametrize(
    ("header", "stored"), [("31", 31.0), ("9" * 400, pacing.MAX_COOLDOWN_SECONDS)]
)
def test_a_cooldown_beyond_the_wait_limit_refuses_without_sending(
    make_reader, notion, clock, shared, private, header, stored
):
    notion.add("GET", PATH, limited(header), ok(page()))
    with pytest.raises(ReadError) as caught:
        make_reader(shared_pacer=shared, max_attempts=3).get_page(PAGE_ID)
    assert caught.value.status == 429
    with open_writer(token=TOKEN, shared_pacer=pacer_for(private, clock)) as writer:
        with pytest.raises(WriteError) as refused:
            writer.create_page(parent=PARENT, raw_properties={})
        assert writer.counters.refused == 1 and writer.counters.attempts == 0
    assert (refused.value.kind, refused.value.outcome) == ("limited", "not_sent")
    assert refused.value.retry_after == stored
    assert refused.value.__context__ is None
    assert not clock.sleeps and len(notion.requests) == 1
    clock.now_monotonic += stored
    make_reader(shared_pacer=pacer_for(private, clock)).get_page(PAGE_ID)
    assert len(notion.requests) == 2


def test_a_waiter_checks_again_after_sleeping(shared, private, clock):
    peer = pacer_for(private, clock, interval_seconds=1)
    assert shared._defer(2)

    def extend(delay: float) -> None:
        clock.sleep(delay)
        if len(clock.sleeps) == 1:
            # Recorded while the first waiter slept; a shorter one is ignored.
            assert peer._defer(5)
            assert peer._defer(1)

    shared._acquire(clock.monotonic, extend)
    assert clock.sleeps == [2, 5]


def test_a_late_turn_never_sends(make_reader, notion, clock, shared, monkeypatch):
    assert shared._defer(29.875)
    original = SharedPacer._transact

    def slow(self: SharedPacer, *args: Any) -> float:
        wait = original(self, *args)
        clock.now_monotonic += 1  # The look itself took a second.
        return wait

    monkeypatch.setattr(SharedPacer, "_transact", slow)
    with pytest.raises(ReadError) as caught:
        make_reader(shared_pacer=shared).get_page(PAGE_ID)
    assert caught.value.kind == "limited" and "wait limit" in str(caught.value)
    assert not notion.requests


def test_oversleeping_past_the_bound_refuses(make_reader, notion, clock, shared):
    assert shared._defer(20)

    def oversleep(seconds: float) -> None:
        clock.sleep(seconds + 15)

    with pytest.raises(ReadError) as caught:
        shared._acquire(clock.monotonic, oversleep)
    assert caught.value.kind == "limited" and caught.value.retry_after is None
    assert clock.sleeps == [35]


def test_too_many_checks_refuse(make_reader, notion, clock, shared, monkeypatch):
    monkeypatch.setattr(SharedPacer, "_transact", lambda self, *args: 0.001)
    with pytest.raises(ReadError) as caught:
        make_reader(shared_pacer=shared).get_page(PAGE_ID)
    assert caught.value.kind == "limited" and caught.value.retry_after is None
    assert len(clock.sleeps) == 64 and not notion.requests


def test_busy_or_corrupt_state_fails_closed(make_reader, notion, shared, private):
    assert shared._defer(0)
    reader = make_reader(shared_pacer=shared)
    with closing(sqlite3.connect(state_file(private))) as db:
        db.execute("BEGIN EXCLUSIVE")
        with pytest.raises(ReadError) as caught:
            reader.get_page(PAGE_ID)
    assert caught.value.kind == "fatal" and caught.value.__context__ is None
    assert str(private) not in str(caught.value)
    state_file(private).write_bytes(b"not a database" * 20)
    with open_writer(token=TOKEN, shared_pacer=shared) as writer:
        with pytest.raises(WriteError) as failed:
            writer.create_page(parent=PARENT, raw_properties={})
    assert (failed.value.kind, failed.value.outcome) == ("fatal", "not_sent")
    assert failed.value.__context__ is None
    assert not notion.requests
    assert reader.counters.refused == 1


@pytest.mark.parametrize("value", [-1.0, float("inf"), "soon", b"\x00"])
def test_an_invalid_stored_deadline_fails_closed(shared, private, clock, value):
    assert shared._defer(1)
    with closing(sqlite3.connect(state_file(private))) as db, db:
        db.execute("UPDATE pacing SET ready = ?", (value,))
    with pytest.raises(ReadError, match="deadline") as caught:
        shared._acquire(clock.monotonic, clock.sleep)
    assert caught.value.kind == "fatal" and caught.value.__context__ is None


def test_a_wall_clock_moved_back_is_capped(shared, private, clock):
    assert shared._defer(1)
    with closing(sqlite3.connect(state_file(private))) as db, db:
        db.execute("UPDATE pacing SET ready = ready + 100000")
    with pytest.raises(ReadError) as caught:
        shared._acquire(clock.monotonic, clock.sleep)
    assert caught.value.retry_after == pacing.MAX_COOLDOWN_SECONDS


KEY = sha256(ALIAS.encode("ascii")).digest()
TABLE = "CREATE TABLE pacing (key BLOB PRIMARY KEY, ready REAL NOT NULL)"
LOOSE = "CREATE TABLE pacing (key BLOB, ready REAL NOT NULL)"
IGNORE = "CREATE TRIGGER t BEFORE INSERT ON pacing BEGIN SELECT RAISE(IGNORE); END"


def make_state(directory: Path, *statements: str, rows: Any = ()) -> None:
    with closing(sqlite3.connect(state_file(directory))) as db, db:
        for statement in statements:
            db.execute(statement)
        db.executemany("INSERT INTO pacing VALUES (?, ?)", rows)
    state_file(directory).chmod(0o600)


def schema_of(directory: Path) -> list[Any]:
    with closing(sqlite3.connect(state_file(directory))) as db:
        return db.execute("SELECT * FROM sqlite_master ORDER BY name").fetchall()


@pytest.mark.parametrize(
    ("statements", "rows"),
    [
        pytest.param([LOOSE], (), id="no-unique-key"),
        pytest.param(
            [LOOSE], [(KEY, WALL_OFFSET - 10), (KEY, WALL_OFFSET + 10)], id="duplicates"
        ),
        pytest.param([TABLE, IGNORE], (), id="trigger-ignores-insert"),
        pytest.param([TABLE, "CREATE TABLE other (x)"], (), id="extra-table"),
        pytest.param([TABLE, "CREATE INDEX extra ON pacing (ready)"], (), id="index"),
        pytest.param([TABLE, "CREATE VIEW extra AS SELECT 1"], (), id="view"),
        pytest.param(
            ["CREATE TABLE pacing (key BLOB PRIMARY KEY, ready REAL)"],
            (),
            id="nullable",
        ),
    ],
)
def test_an_unexpected_schema_fails_closed_and_is_kept(
    make_reader, notion, clock, private, statements, rows
):
    make_state(private, *statements, rows=rows)
    before = schema_of(private)
    notion.add("GET", PATH, ok(page()), ok(page()))
    for _ in range(2):
        with pytest.raises(ReadError) as caught:
            make_reader(shared_pacer=pacer_for(private, clock)).get_page(PAGE_ID)
        assert caught.value.kind == "fatal" and caught.value.__context__ is None
        assert str(caught.value) == "Shared pacing state is unavailable."
    assert not pacer_for(private, clock)._defer(1)
    assert not notion.requests and not clock.sleeps
    assert schema_of(private) == before


@pytest.mark.parametrize(
    ("statements", "rows"),
    [
        pytest.param([LOOSE], [(KEY, WALL_OFFSET - 10)], id="second-row"),
        pytest.param([TABLE, IGNORE], (), id="insert-ignored"),
        pytest.param(
            [
                TABLE,
                "CREATE TRIGGER t AFTER INSERT ON pacing BEGIN "
                "UPDATE pacing SET ready = 0; END",
            ],
            (),
            id="value-rewritten",
        ),
    ],
)
def test_a_turn_is_granted_only_once_read_back(
    make_reader, notion, clock, private, monkeypatch, statements, rows
):
    # Even past the schema check, a write that did not land admits nothing.
    monkeypatch.setattr(pacing, "_check_schema", lambda db: None, raising=False)
    make_state(private, *statements, rows=rows)
    notion.add("GET", PATH, ok(page()))
    with pytest.raises(ReadError) as caught:
        make_reader(shared_pacer=pacer_for(private, clock)).get_page(PAGE_ID)
    assert caught.value.kind == "fatal" and caught.value.__context__ is None
    assert not pacer_for(private, clock)._defer(1)
    assert not notion.requests


def _try_to_write(file: Path, result: Any) -> None:
    with closing(sqlite3.connect(file, timeout=0, isolation_level=None)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            result.put("locked")
        else:
            db.execute("ROLLBACK")
            result.put("acquired")
    assert not conftest.attempts


@pytest.mark.skipif(os.name != "posix", reason="POSIX record locks")
def test_a_file_check_keeps_another_threads_sqlite_lock(private, clock, monkeypatch):
    holder = pacer_for(private, clock)
    checker = pacer_for(private, clock)
    assert holder._defer(0)
    inside, release = threading.Event(), threading.Event()
    original = SharedPacer._decide

    def held(self: SharedPacer, db: Any, *args: Any) -> float:
        wait = original(self, db, *args)
        if self is holder:
            inside.set()
            assert release.wait(timeout=20)
        return wait

    monkeypatch.setattr(SharedPacer, "_decide", held)
    recorded: list[bool] = []
    thread = threading.Thread(target=lambda: recorded.append(holder._defer(3)))
    thread.start()
    try:
        assert inside.wait(timeout=20)
        # Another session's look, on another thread, checks the same file.
        checker._check_file()
        context = multiprocessing.get_context("spawn")
        result = context.Queue()
        _run(
            [context.Process(target=_try_to_write, args=(state_file(private), result))]
        )
        assert result.get(timeout=5) == "locked"
    finally:
        release.set()
        thread.join(timeout=20)
    assert recorded == [True]


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_the_file_is_created_private(make_reader, notion, private, clock):
    notion.add("GET", PATH, ok(page()))
    make_reader(shared_pacer=pacer_for(private, clock)).get_page(PAGE_ID)
    info = os.lstat(state_file(private))
    assert stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
@pytest.mark.parametrize("target", ["directory", "file", "symlink", "missing"])
def test_a_directory_others_can_use_fails_closed(
    make_reader, notion, private, clock, target
):
    pacer = pacer_for(private, clock)
    if target == "directory":
        private.chmod(0o750)
    elif target == "file":
        state_file(private).touch(mode=0o644)
        state_file(private).chmod(0o644)
    elif target == "symlink":
        (private / "elsewhere").touch(mode=0o600)
        state_file(private).symlink_to(private / "elsewhere")
    else:
        pacer = pacer_for(private / "absent", clock)
    try:
        with pytest.raises(ReadError) as caught:
            make_reader(shared_pacer=pacer).get_page(PAGE_ID)
    finally:
        private.chmod(0o700)
    assert caught.value.kind == "fatal" and caught.value.__context__ is None
    assert str(private) not in str(caught.value)
    assert not notion.requests


def test_an_unrecorded_cooldown_stops_retries_and_is_kept(
    make_reader, notion, clock, shared, private, request
):
    stack = ExitStack()
    request.addfinalizer(stack.close)

    def lock_then_limit(request: httpx.Request) -> httpx.Response:
        db = stack.enter_context(closing(sqlite3.connect(state_file(private))))
        db.execute("BEGIN EXCLUSIVE")
        return limited("2")

    notion.add("GET", PATH, lock_then_limit)
    with pytest.raises(ReadError) as caught:
        make_reader(shared_pacer=shared, max_attempts=3).get_page(PAGE_ID)
    assert caught.value.status == 429 and caught.value.retry_after == 2
    assert caught.value.__notes__ == ["The shared cooldown could not be recorded."]
    assert caught.value.__context__ is None
    assert len(notion.requests) == 1 and not clock.sleeps
    stack.close()
    # The same pacer still knows the cooldown and records it on its next look.
    notion.add("GET", PATH, ok(page()))
    make_reader(shared_pacer=shared).get_page(PAGE_ID)
    assert clock.sleeps == [2]
    assert shared._pending == 0


def test_an_unrecorded_write_cooldown_keeps_the_note(notion, shared, private, request):
    stack = ExitStack()
    request.addfinalizer(stack.close)

    def lock_then_limit(request: httpx.Request) -> httpx.Response:
        db = stack.enter_context(closing(sqlite3.connect(state_file(private))))
        db.execute("BEGIN EXCLUSIVE")
        return limited("1")

    notion.add("POST", "/v1/pages", lock_then_limit)
    with open_writer(token=TOKEN, shared_pacer=shared) as writer:
        with pytest.raises(WriteError) as caught:
            writer.create_page(parent=PARENT, raw_properties={})
    assert caught.value.outcome == "rejected"
    assert caught.value.__notes__ == ["The shared cooldown could not be recorded."]


@pytest.mark.parametrize("answer", ["ok", "limited"])
def test_a_send_held_after_its_grant_is_still_sent_as_designed(
    make_reader, notion, clock, private, monkeypatch, answer
):
    # Accepted behaviour: grants are spaced, sends are not checked again. A
    # granted request whose process pauses before sending is still sent,
    # even next to another process's request or after its cooldown.
    sends: list[tuple[str, float]] = []

    def answered(name: str, response: httpx.Response) -> Any:
        def reply(request: httpx.Request) -> httpx.Response:
            sends.append((name, clock.now_monotonic))
            return response

        return reply

    second_reply = ok(page()) if answer == "ok" else limited("5")
    notion.add("GET", PATH, answered("second", second_reply))
    notion.add("GET", PATH, answered("first", ok(page())))
    first_pacer = pacer_for(private, clock)
    second = make_reader(shared_pacer=pacer_for(private, clock))
    grant = first_pacer._acquire

    def paused_after_grant(*args: Any) -> None:
        grant(*args)
        # Granted, not yet sent: another process takes its turn meanwhile.
        if answer == "ok":
            second.get_page(PAGE_ID)
        else:
            with pytest.raises(ReadError):
                second.get_page(PAGE_ID)

    monkeypatch.setattr(first_pacer, "_acquire", paused_after_grant)
    assert make_reader(shared_pacer=first_pacer).get_page(PAGE_ID) == page()
    # The second grant came a full interval after the first ...
    assert clock.sleeps == [0.5]
    # ... yet both requests were sent at the same moment.
    assert sends == [("second", 1000.5), ("first", 1000.5)]
    with closing(sqlite3.connect(state_file(private))) as db:
        (ready,) = db.execute("SELECT ready FROM pacing").fetchone()
    # A cooldown recorded after the first grant did not hold its send back.
    expected = 1000.5 + (5 if answer == "limited" else 0.5)
    assert ready == WALL_OFFSET + expected


class _Connection:
    """A pacing state connection with seams around BEGIN and close."""

    def __init__(
        self,
        db: sqlite3.Connection,
        before_begin: Any = None,
        after_close: Any = None,
    ) -> None:
        self._db = db
        self._before_begin = before_begin
        self._after_close = after_close

    def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
        if sql.startswith("BEGIN ") and self._before_begin is not None:
            self._before_begin()
        return self._db.execute(sql, *args)

    def close(self) -> None:
        self._db.close()
        if self._after_close is not None:
            self._after_close()


def test_a_cooldown_left_pending_by_another_thread_is_kept(shared, clock, monkeypatch):
    real = sqlite3.connect
    failing: list[bool] = []
    after_close: list[Any] = []

    def connect(*args: Any, **kwargs: Any) -> _Connection:
        if failing:
            failing.pop()
            raise sqlite3.OperationalError("database is locked")
        hook = after_close.pop() if after_close else None
        return _Connection(real(*args, **kwargs), after_close=hook)

    monkeypatch.setattr(sqlite3, "connect", connect)
    failing.append(True)
    assert not shared._defer(2)
    recorded: list[bool] = []

    def other_session() -> None:
        failing.append(True)
        recorded.append(shared._defer(10))

    def between_commit_and_clear() -> None:
        # This look has committed the 2 s cooldown. Before it returns, a
        # session on another thread sees 10 s that it cannot record.
        thread = threading.Thread(target=other_session)
        thread.start()
        thread.join(timeout=20)

    after_close.append(between_commit_and_clear)
    shared._acquire(clock.monotonic, clock.sleep)
    assert recorded == [False]
    # The 10 s cooldown was kept, waited for and then recorded.
    assert clock.sleeps == [2, 8]
    assert shared._pending == 0


def _seam_begin(monkeypatch: pytest.MonkeyPatch, before_begin: Any) -> None:
    real = sqlite3.connect

    def connect(*args: Any, **kwargs: Any) -> _Connection:
        return _Connection(real(*args, **kwargs), before_begin=before_begin)

    monkeypatch.setattr(sqlite3, "connect", connect)


def test_waiting_for_the_state_lock_is_counted_when_refused(
    make_reader, notion, clock, shared, private, monkeypatch
):
    assert shared._defer(0)

    def lock_wait() -> None:
        clock.now_monotonic += 0.25  # The look waits out its busy timeout.

    with closing(sqlite3.connect(state_file(private))) as holder:
        holder.execute("BEGIN EXCLUSIVE")
        # No real wait: SQLite gives up at once, the seam stands in for it.
        monkeypatch.setattr(pacing, "_BUSY_SECONDS", 0.0)
        _seam_begin(monkeypatch, lock_wait)
        reader = make_reader(shared_pacer=shared)
        with pytest.raises(ReadError) as caught:
            reader.get_page(PAGE_ID)
    assert caught.value.kind == "fatal"
    assert reader.counters.refused == 1 and reader.counters.attempts == 0
    assert reader.counters.waited_seconds == 0.25
    assert not clock.sleeps and not notion.requests


def test_lock_waits_and_sleeps_are_each_counted_once(
    make_reader, notion, clock, shared, monkeypatch
):
    assert shared._defer(2)

    def lock_wait() -> None:
        clock.now_monotonic += 0.25

    _seam_begin(monkeypatch, lock_wait)
    notion.add("GET", PATH, ok(page()))
    reader = make_reader(shared_pacer=shared)
    assert reader.get_page(PAGE_ID) == page()
    # Two looks each waited 0.25 s for the lock, with one sleep between.
    assert clock.sleeps == [1.75]
    assert reader.counters.waited_seconds == 2.25


class _BusyConnection:
    """A state connection whose lock waits pass on the fake clock.

    SQLite is given no busy timeout, so it never really waits. A statement
    it refuses as locked moves the clock to the end of the busy timeout the
    look asked for, counted from the statement's start, as SQLite's busy
    handler does over one statement. `before_begin` runs inside BEGIN.
    """

    def __init__(
        self, db: sqlite3.Connection, clock: FakeClock, busy: float, before_begin: Any
    ) -> None:
        self._db = db
        self._clock = clock
        self._busy = busy
        self._before_begin = before_begin

    def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
        started = self._clock.now_monotonic
        if sql.startswith("BEGIN ") and self._before_begin is not None:
            self._before_begin()
        try:
            return self._db.execute(sql, *args)
        except sqlite3.OperationalError as error:
            if "locked" in str(error):
                end = started + self._busy
                self._clock.now_monotonic = max(self._clock.now_monotonic, end)
            raise

    def close(self) -> None:
        self._db.close()


# The real connect, for this test's own connections while the seam is in.
_connect = sqlite3.connect


def _model_busy_waits(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, before_begin: Any = None
) -> list[float]:
    """Route state connections through `_BusyConnection`; their timeouts."""
    timeouts: list[float] = []

    def connect(*args: Any, timeout: float, **kwargs: Any) -> _BusyConnection:
        timeouts.append(timeout)
        db = _connect(*args, timeout=0, **kwargs)
        return _BusyConnection(db, clock, timeout, before_begin)

    monkeypatch.setattr(sqlite3, "connect", connect)
    return timeouts


def _open_read(file: Path) -> sqlite3.Connection:
    """Hold a read transaction, SQLite's SHARED lock, on the state file."""
    db = _connect(file, timeout=0, isolation_level=None)
    db.execute("BEGIN")
    db.execute("SELECT ready FROM pacing").fetchall()
    return db


def _stored(file: Path) -> list[Any]:
    with closing(_connect(file)) as db:
        return db.execute("SELECT ready FROM pacing").fetchall()


def test_a_held_reader_is_waited_for_once_and_refuses(
    make_reader, notion, clock, shared, private, monkeypatch
):
    assert shared._defer(0)
    before = _stored(state_file(private))
    with closing(_open_read(state_file(private))):
        timeouts = _model_busy_waits(monkeypatch, clock)
        reader = make_reader(shared_pacer=shared)
        started = clock.now_monotonic
        with pytest.raises(ReadError) as caught:
            reader.get_page(PAGE_ID)
        # One look waited once, for its 0.25 s, and counted all of it.
        assert timeouts == [0.25]
        assert clock.now_monotonic - started == 0.25
        assert reader.counters.waited_seconds == 0.25
    assert caught.value.kind == "fatal"
    assert reader.counters.refused == 1 and reader.counters.attempts == 0
    assert not clock.sleeps and not notion.requests
    assert _stored(state_file(private)) == before


def test_a_held_reader_is_waited_for_once_when_recording_a_cooldown(
    clock, shared, private, monkeypatch
):
    assert shared._defer(0)
    before = _stored(state_file(private))
    waited: list[float] = []
    with closing(_open_read(state_file(private))):
        _model_busy_waits(monkeypatch, clock)
        started = clock.now_monotonic
        assert not shared._defer(3, clock.monotonic, waited.append)
        assert clock.now_monotonic - started == 0.25
    assert waited == [0.25]
    assert shared._pending == WALL_OFFSET + 1003
    assert _stored(state_file(private)) == before


def test_a_reader_released_during_the_wait_is_granted(
    make_reader, notion, clock, shared, private, monkeypatch
):
    assert shared._defer(0)
    held = _open_read(state_file(private))

    def release() -> None:
        clock.now_monotonic += 0.125  # The reader finishes inside the wait.
        held.close()

    _model_busy_waits(monkeypatch, clock, release)
    notion.add("GET", PATH, ok(page()))
    reader = make_reader(shared_pacer=shared)
    assert reader.get_page(PAGE_ID) == page()
    assert reader.counters.waited_seconds == 0.125
    assert len(notion.requests) == 1 and not clock.sleeps


def test_a_reader_and_a_writer_are_waited_for_within_the_admission_bound(
    make_reader, notion, clock, shared, private, monkeypatch
):
    # The first look sleeps until only 0.1875 s of admission time is left.
    assert shared._defer(pacing.MAX_WAIT_SECONDS - 0.1875)
    file = state_file(private)
    writer = sqlite3.connect(file, timeout=0, isolation_level=None)
    held = sqlite3.connect(file, timeout=0, isolation_level=None)
    looks: list[None] = []

    def contended() -> None:
        looks.append(None)
        if len(looks) == 2:
            # A writer holds RESERVED and a reader takes SHARED beside it;
            # the writer gives up 0.125 s into this look's wait.
            writer.execute("BEGIN IMMEDIATE")
            held.execute("BEGIN")
            held.execute("SELECT ready FROM pacing").fetchall()
            clock.now_monotonic += 0.125
            writer.execute("ROLLBACK")

    with closing(writer), closing(held):
        timeouts = _model_busy_waits(monkeypatch, clock, contended)
        reader = make_reader(shared_pacer=shared)
        started = clock.now_monotonic
        with pytest.raises(ReadError) as caught:
            reader.get_page(PAGE_ID)
    assert timeouts == [0.25, 0.1875]
    # The second look's lock wait ended with the admission bound.
    assert clock.now_monotonic - started == pacing.MAX_WAIT_SECONDS
    assert reader.counters.waited_seconds == pacing.MAX_WAIT_SECONDS
    assert caught.value.kind == "fatal"
    assert reader.counters.refused == 1 and reader.counters.attempts == 0
    assert not notion.requests


def test_without_a_shared_pacer_the_clock_is_read_as_before(notion, monkeypatch):
    reads: list[None] = []

    def monotonic() -> float:
        reads.append(None)
        return 5.0

    runtime = _reader._Runtime(
        transport=httpx.MockTransport(notion.handler),
        sleep=lambda seconds: None,
        monotonic=monotonic,
    )
    monkeypatch.setattr(_reader, "_runtime", lambda: runtime)
    notion.add("GET", PATH, ok(page()), ok(page()))
    with open_reader(token=TOKEN, min_interval_seconds=1) as reader:
        reader.get_page(PAGE_ID)
        reader.get_page(PAGE_ID)
    # One read when each request ends, one to pace the second request.
    assert len(reads) == 3


@pytest.mark.parametrize(
    "options",
    [
        {"interval_seconds": True},
        {"interval_seconds": 0},
        {"interval_seconds": float("nan")},
        {"interval_seconds": 31},
        {"interval_seconds": "1"},
        {"alias": ""},
        {"alias": "x" * 65},
        {"alias": "has space"},
        {"alias": 3},
    ],
)
def test_invalid_settings(private, options):
    options = {"alias": ALIAS, "interval_seconds": 1} | options
    with pytest.raises(ValueError):
        SharedPacer(private, **options)
    assert not list(private.iterdir())


def test_platforms_without_posix_ownership_are_refused(private, monkeypatch):
    monkeypatch.setattr(pacing, "_POSIX", False)
    with pytest.raises(NotImplementedError) as caught:
        SharedPacer(private, alias=ALIAS, interval_seconds=1)
    # Callers that catch RuntimeError for an unusable pacer also catch this.
    assert isinstance(caught.value, RuntimeError)
    assert str(private) not in str(caught.value)
    assert not list(private.iterdir())


def _run_bounded(target: Any) -> tuple[bool, float, list[Exception]]:
    """Run `target` on a thread; whether it finished in 5 s, its time, errors."""
    errors: list[Exception] = []

    def run() -> None:
        try:
            target()
        except Exception as caught:
            errors.append(caught)

    worker = threading.Thread(target=run, daemon=True)
    started = time.monotonic()
    worker.start()
    worker.join(timeout=5)
    return not worker.is_alive(), time.monotonic() - started, errors


def test_a_held_file_lock_refuses_within_the_busy_timeout(
    make_reader, notion, shared, private, monkeypatch
):
    assert shared._defer(0)
    monkeypatch.setattr(pacing, "_BUSY_SECONDS", 0.05)
    reader = make_reader(shared_pacer=shared)
    # Another thread of this process is stuck while holding the lock.
    assert pacing._FILE_LOCK.acquire(timeout=1)
    try:
        finished, elapsed, errors = _run_bounded(lambda: reader.get_page(PAGE_ID))
    finally:
        pacing._FILE_LOCK.release()
    assert finished and elapsed < 2
    assert [type(e) for e in errors] == [ReadError]
    failure = errors[0]
    assert isinstance(failure, ReadError) and failure.kind == "fatal"
    assert failure.__context__ is None and str(private) not in str(failure)
    assert reader.counters.refused == 1 and reader.counters.attempts == 0
    assert not notion.requests


def test_a_held_file_lock_keeps_a_cooldown_local(shared, clock, monkeypatch):
    monkeypatch.setattr(pacing, "_BUSY_SECONDS", 0.05)
    recorded: list[bool] = []
    assert pacing._FILE_LOCK.acquire(timeout=1)
    try:
        finished, elapsed, errors = _run_bounded(
            lambda: recorded.append(shared._defer(5))
        )
    finally:
        pacing._FILE_LOCK.release()
    assert finished and elapsed < 2 and not errors
    assert recorded == [False]
    # Kept for the next look that can write it.
    assert shared._pending == WALL_OFFSET + clock.now_monotonic + 5


def test_waiting_for_the_file_lock_is_counted(shared, monkeypatch):
    ticks = iter([10.0, 10.75])
    waits: list[float] = []
    monkeypatch.setattr(pacing, "_BUSY_SECONDS", 0.05)
    assert pacing._FILE_LOCK.acquire(timeout=1)
    try:
        with pytest.raises(ReadError):
            pacing._lock_file(0.05, lambda: next(ticks), waits.append)
    finally:
        pacing._FILE_LOCK.release()
    assert waits == [0.75]


class _Interrupted(BaseException):
    """Stands in for KeyboardInterrupt without stopping the test run."""


@pytest.mark.parametrize("fails", ["waited", "clock", "interrupt"])
def test_a_failed_lock_wait_report_releases_the_file_lock(
    make_reader, notion, shared, fails
):
    ticks = iter([1.0, 2.0])

    def clock() -> float:
        value = next(ticks, None)
        if value is None or (fails == "clock" and value == 2.0):
            raise RuntimeError("clock failed")
        return value

    def report(seconds: float) -> None:
        raise _Interrupted if fails == "interrupt" else RuntimeError("report")

    expected = _Interrupted if fails == "interrupt" else RuntimeError
    with pytest.raises(expected):
        pacing._lock_file(0.05, clock, report)
    # The lock was taken and is free again: nothing in this process is stuck.
    assert pacing._FILE_LOCK.acquire(blocking=False)
    pacing._FILE_LOCK.release()
    notion.add("GET", PATH, ok(page()))
    assert make_reader(shared_pacer=shared).get_page(PAGE_ID) == page()


def _connect_timeouts(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    timeouts: list[float] = []
    real = sqlite3.connect

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        timeouts.append(kwargs["timeout"])
        return real(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    return timeouts


def test_the_transaction_wait_gets_only_the_admission_time_left(shared, monkeypatch):
    timeouts = _connect_timeouts(monkeypatch)
    # The file lock took 0.2 s of the 0.25 s left before the deadline.
    ticks = iter([10.0, 10.2, 10.2, 10.2, 10.2, 10.2])
    waits: list[float] = []
    shared._transact(None, 0.25, lambda: next(ticks), waits.append, 10.25)
    assert timeouts == [pytest.approx(0.05)]
    # The file lock wait, then the transaction's, each reported once.
    assert waits == [pytest.approx(0.2), 0.0]


def test_no_transaction_wait_starts_after_the_admission_deadline(shared, monkeypatch):
    timeouts = _connect_timeouts(monkeypatch)
    ticks = iter([10.0, 10.3, 10.3])
    with pytest.raises(ReadError) as caught:
        shared._transact(None, 0.25, lambda: next(ticks), [].append, 10.25)
    assert caught.value.kind == "limited"
    assert not timeouts
    assert pacing._FILE_LOCK.acquire(blocking=False)
    pacing._FILE_LOCK.release()


class _SetupClock:
    """A monotonic clock that a test moves while the state file is opened."""

    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _Recording:
    """A state connection that records the statements it runs."""

    def __init__(self, db: sqlite3.Connection, statements: list[str]) -> None:
        self._db = db
        self._statements = statements

    def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
        self._statements.append(sql)
        return self._db.execute(sql, *args)

    def close(self) -> None:
        self._db.close()


def _slow_setup(
    monkeypatch: pytest.MonkeyPatch, clock: _SetupClock, setup: float
) -> list[str]:
    statements: list[str] = []
    real = sqlite3.connect

    def connect(*args: Any, **kwargs: Any) -> _Recording:
        clock.now += setup  # Checking and opening the file took this long.
        return _Recording(real(*args, **kwargs), statements)

    monkeypatch.setattr(sqlite3, "connect", connect)
    return statements


def test_no_transaction_starts_once_setup_used_up_the_admission(shared, monkeypatch):
    clock = _SetupClock(10.0)
    statements = _slow_setup(monkeypatch, clock, 0.3)
    with pytest.raises(ReadError) as caught:
        shared._transact(None, 0.25, clock, [].append, 10.25)
    assert caught.value.kind == "limited"
    assert not any(s.startswith("BEGIN") for s in statements)
    assert pacing._FILE_LOCK.acquire(blocking=False)
    pacing._FILE_LOCK.release()


def test_setup_time_shortens_the_transaction_wait_again(shared, monkeypatch):
    clock = _SetupClock(10.0)
    statements = _slow_setup(monkeypatch, clock, 0.2)
    shared._transact(None, 0.25, clock, [].append, 10.25)
    begin = next(i for i, s in enumerate(statements) if s.startswith("BEGIN"))
    assert statements[:begin] == ["PRAGMA busy_timeout = 50"]


@pytest.mark.parametrize("setup, pragma", [(0.2, 50), (0.1996, 50), (0.2498, 0)])
def test_the_transaction_wait_never_rounds_past_the_deadline(
    shared, monkeypatch, setup, pragma
):
    clock = _SetupClock(10.0)
    statements = _slow_setup(monkeypatch, clock, setup)
    if pragma:
        shared._transact(None, 0.25, clock, [].append, 10.25)
        begin = next(i for i, s in enumerate(statements) if s.startswith("BEGIN"))
        assert statements[:begin] == [f"PRAGMA busy_timeout = {pragma}"]
    else:
        # Less than one whole millisecond left: no transaction wait starts.
        with pytest.raises(ReadError) as caught:
            shared._transact(None, 0.25, clock, [].append, 10.25)
        assert caught.value.kind == "limited"
        assert not any(s.startswith("BEGIN") for s in statements)
    assert pacing._FILE_LOCK.acquire(blocking=False)
    pacing._FILE_LOCK.release()


class _RecordingLock:
    """Stands in for `_FILE_LOCK`, recording each timeout it is given."""

    def __init__(self) -> None:
        self.timeouts: list[float] = []

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        self.timeouts.append(timeout)
        return True

    def release(self) -> None:
        pass


@pytest.mark.parametrize(
    "now, expected", [(10.0, 0.05), (10.2001, 0.0499), (10.2, 0.05)]
)
def test_the_file_lock_wait_is_cut_to_the_admission_time_left(
    monkeypatch, now, expected
):
    lock = _RecordingLock()
    monkeypatch.setattr(pacing, "_FILE_LOCK", lock)
    pacing._lock_file(0.05, lambda: now, [].append, 10.25)
    assert lock.timeouts == [pytest.approx(expected)]


def test_no_file_lock_wait_starts_after_the_admission_deadline(monkeypatch):
    lock = _RecordingLock()
    monkeypatch.setattr(pacing, "_FILE_LOCK", lock)
    with pytest.raises(ReadError) as caught:
        pacing._lock_file(0.05, lambda: 10.25, [].append, 10.25)
    assert caught.value.kind == "limited"
    assert not lock.timeouts


def test_without_a_deadline_the_file_lock_wait_is_unchanged(monkeypatch):
    lock = _RecordingLock()
    monkeypatch.setattr(pacing, "_FILE_LOCK", lock)
    pacing._lock_file(0.25, lambda: 99.0, [].append)
    assert lock.timeouts == [0.25]


def test_an_admission_passes_its_deadline_to_the_file_lock(shared, monkeypatch):
    lock = _RecordingLock()
    monkeypatch.setattr(pacing, "_FILE_LOCK", lock)
    shared._transact(None, 0.25, lambda: 10.2, [].append, 10.25)
    assert lock.timeouts == [pytest.approx(0.05)]


def test_relative_or_odd_directories_are_refused():
    for directory in ("relative/dir", b"/bytes", None):
        with pytest.raises(ValueError):
            SharedPacer(directory, alias=ALIAS, interval_seconds=1)  # type: ignore[arg-type]


def test_a_pacer_must_be_a_shared_pacer(make_reader, private):
    with pytest.raises(ReadError) as caught:
        make_reader(shared_pacer=TOKEN)
    assert caught.value.kind == "invalid" and TOKEN not in str(caught.value)
    assert not list(private.iterdir())


def test_repr_shows_no_path(private):
    pacer = SharedPacer(private, alias=ALIAS, interval_seconds=1)
    assert str(private) not in repr(pacer) and ALIAS in repr(pacer)


def test_pacing_imports_without_sqlite(monkeypatch):
    monkeypatch.setitem(sys.modules, "sqlite3", None)
    runpy.run_path(pacing.__file__)


def test_the_default_clock_is_wall_time(private):
    assert SharedPacer(private, alias=ALIAS, interval_seconds=1)._clock is time.time


# Two real processes. Each answers from its own fake transport with the real
# clock, compressed to fractions of a second, against one shared directory.


def _wire_worker(record: Any) -> None:
    _reader._runtime = lambda: _reader._Runtime(transport=httpx.MockTransport(record))


def _start_together(directory: Path, barrier: Any, starts: Any, looks: Any) -> None:
    def record(request: httpx.Request) -> httpx.Response:
        starts.put(time.time())
        return ok(page())

    _wire_worker(record)
    pacer = SharedPacer(directory, alias=ALIAS, interval_seconds=0.2)
    decide = pacer._decide
    seen: list[tuple[float, float]] = []

    def recording(db: Any, *args: Any) -> float:
        # Every look, with the deadline its own transaction left stored.
        wait = decide(db, *args)
        (ready,) = db.execute("SELECT ready FROM pacing").fetchone()
        seen.append((wait, ready))
        return wait

    pacer._decide = recording
    with open_reader(token=TOKEN, shared_pacer=pacer) as reader:
        barrier.wait(timeout=20)
        reader.get_page(PAGE_ID)
    looks.put(seen)
    assert not conftest.attempts


def _limited_first(directory: Path, starts: Any, done: Any) -> None:
    def record(request: httpx.Request) -> httpx.Response:
        starts.put(("limited", time.time()))
        return limited("0.6")

    _wire_worker(record)
    pacer = SharedPacer(directory, alias=ALIAS, interval_seconds=0.01)
    with open_reader(token=TOKEN, shared_pacer=pacer) as reader:
        try:
            reader.get_page(PAGE_ID)
        except ReadError:
            pass
    done.set()
    assert not conftest.attempts


def _waits_for_the_other(directory: Path, starts: Any, done: Any) -> None:
    def record(request: httpx.Request) -> httpx.Response:
        starts.put(("after", time.time()))
        return ok(page())

    _wire_worker(record)
    pacer = SharedPacer(directory, alias=ALIAS, interval_seconds=0.01)
    done.wait(timeout=20)
    with open_reader(token=TOKEN, shared_pacer=pacer) as reader:
        reader.get_page(PAGE_ID)
    assert not conftest.attempts


def _run(processes: list[Any]) -> None:
    with ExitStack() as stack:
        for process in processes:
            process.start()
            stack.callback(_cleanup, process)
        for process in processes:
            process.join(timeout=30)
            assert process.exitcode == 0


def _cleanup(process: Any) -> None:
    if process.is_alive():
        process.kill()
    process.join(timeout=5)
    process.close()


def test_simultaneous_starts_in_separate_processes(private):
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(3)
    starts = context.Queue()
    looks = context.Queue()
    _run(
        [
            context.Process(
                target=_start_together, args=(private, barrier, starts, looks)
            )
            for _ in range(3)
        ]
    )
    seen = sorted(starts.get(timeout=5) for _ in range(3))
    every = [look for _ in range(3) for look in looks.get(timeout=5)]
    # Each process was admitted exactly once; every other look waited and
    # left the deadline as it found it.
    granted = [ready for wait, ready in every if wait == 0]
    assert len(granted) == 3
    assert {ready for wait, ready in every if wait > 0} <= set(granted)
    first, second, third = sorted(granted)
    assert second >= first + 0.2 and third >= second + 0.2
    # Only grants are spaced. Unloaded, sends follow them closely, so this
    # loose bound on the wire times allows for scheduling jitter.
    assert seen[2] - seen[0] >= 0.3


def test_a_retry_after_in_one_process_delays_another(private):
    context = multiprocessing.get_context("spawn")
    starts = context.Queue()
    done = context.Event()
    _run(
        [
            context.Process(target=_limited_first, args=(private, starts, done)),
            context.Process(target=_waits_for_the_other, args=(private, starts, done)),
        ]
    )
    times = dict(starts.get(timeout=5) for _ in range(2))
    # The cooldown is recorded after the 429 arrived, so it ends no earlier
    # than 0.6 s after that request started.
    assert times["after"] >= times["limited"] + 0.6
