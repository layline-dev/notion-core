"""Opt-in pacing shared by sessions in separate processes on one host.

A `SharedPacer` keeps one small SQLite file in a private directory. Every
session given a pacer with the same directory and alias takes its turn from
that file before each attempt, and records there any `Retry-After` a rate
limited answer asked for, so the other sessions wait for it too.
"""

import contextlib
import math
import os
import re
import stat
import threading
import time
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Any

from notion_core._errors import ReadError

__all__ = ["SharedPacer"]

FILENAME = "notion-pacing.sqlite3"

# The longest one admission may wait, and how many times it may look.
MAX_WAIT_SECONDS = 30.0
_MAX_CHECKS = 64
# How long one look waits for another process's transaction.
_BUSY_SECONDS = 0.25
# The longest cooldown stored from one Retry-After. A longer or unreadably
# large one is stored as this, so one answer cannot stop every process for
# good; the session that received it still sees the full value.
MAX_COOLDOWN_SECONDS = 900.0

_ALIAS = re.compile(r"[A-Za-z0-9_-]{1,64}")
_UNAVAILABLE = "Shared pacing state is unavailable."
_UNSAFE = "Shared pacing needs a private directory and file owned by this user."
_LATE = "Shared pacing could not admit the request within its wait limit."

_TABLE = "CREATE TABLE pacing (key BLOB PRIMARY KEY, ready REAL NOT NULL)"
# The whole of sqlite_master for a file this module made, by type and name.
_SCHEMA = [
    ("index", "sqlite_autoindex_pacing_1", "pacing", None),
    ("table", "pacing", "pacing", _TABLE),
]
# Held while a look checks, perhaps creates, and connects to the file, by
# every pacer in this process whatever its directory; see `_check_file`. A
# look waits for it at most as long as the per-look SQLite busy timeout.
_FILE_LOCK = threading.Lock()
# The ownership and mode checks rely on POSIX file permissions.
_POSIX = os.name == "posix"
_PLATFORM = "Shared pacing needs POSIX file ownership checks and is not supported here."


class SharedPacer:
    """Share a grant interval and rate-limit cooldowns between processes.

    - `directory`: an existing absolute path to a directory only this OS
      user can use (mode 0700 on POSIX). It is not created.
    - `alias`: 1 to 64 ASCII letters, digits, `_` or `-` naming the shared
      budget, such as one per integration. Only its SHA-256 is stored.
    - `interval_seconds`: the least time between any two turns granted to
      sessions using this directory and alias, from 0.001 to 30.

    Grants for one alias are at least the interval apart across processes,
    so the average request rate is bounded by the interval. A granted
    request is sent without a further check: a process delayed between its
    grant and its send can send close to another, and a request already
    granted when another process records a cooldown is still sent.

    Only processes running as the same OS user can share a pacer: the
    directory and file must belong to that user, and anyone able to write
    the state could delay or defeat every other participant.

    Invalid settings raise `ValueError`. On a platform without POSIX file
    ownership, such as Windows, construction raises `NotImplementedError`.
    Nothing is read or written until a session first sends. One pacer may
    be used by several sessions and threads; each look opens its own SQLite
    connection.
    """

    def __init__(
        self, directory: str | os.PathLike[str], *, alias: str, interval_seconds: float
    ) -> None:
        if (
            not isinstance(directory, str | os.PathLike)
            or not isinstance(alias, str)
            or not _ALIAS.fullmatch(alias)
            or isinstance(interval_seconds, bool)
            or not isinstance(interval_seconds, int | float)
            or not 0.001 <= interval_seconds <= 30
        ):
            raise ValueError("Invalid shared pacing settings.")
        if not _POSIX:
            raise NotImplementedError(_PLATFORM)
        path = Path(directory)
        if not path.is_absolute():
            raise ValueError("Invalid shared pacing settings.")
        self._directory = path
        self._file = path / FILENAME
        self._alias = alias
        self._key = sha256(alias.encode("ascii")).digest()
        self._interval = float(interval_seconds)
        # A cooldown this process saw but could not record yet. It is
        # respected here and written with the next successful look. Guarded
        # by `_lock`: sessions on other threads may share this pacer.
        self._lock = threading.Lock()
        self._pending = 0.0
        # The shared deadline is wall-clock time: monotonic clocks of
        # different processes need not share a reference point.
        self._clock: Callable[[], float] = time.time

    def __repr__(self) -> str:
        return f"SharedPacer(alias={self._alias!r}, interval_seconds={self._interval})"

    def _check_file(self) -> None:
        """Refuse a directory or file another user could change.

        Creates a missing file; call it holding `_FILE_LOCK`.
        """
        # An existing file is never opened here, only examined with lstat:
        # on POSIX, closing any descriptor for a file releases every lock
        # this process holds on it, including SQLite's for a transaction on
        # another thread. A missing file is created exclusively and closed
        # under `_FILE_LOCK`, before any connection in this process opens it.
        info = os.lstat(self._directory)
        if not stat.S_ISDIR(info.st_mode) or not _private(info):
            raise ReadError("fatal", _UNSAFE)
        try:
            info = os.lstat(self._file)
        except FileNotFoundError:
            flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            # Another process may have created it first; that file is checked.
            with contextlib.suppress(FileExistsError):
                os.close(os.open(self._file, flags, 0o600))
            info = os.lstat(self._file)
        if not stat.S_ISREG(info.st_mode) or not _private(info):
            raise ReadError("fatal", _UNSAFE)

    def _transact(
        self,
        cooldown: float | None,
        busy: float,
        monotonic: Callable[[], float] | None = None,
        waited: Callable[[float], None] | None = None,
        deadline: float | None = None,
    ) -> float:
        """Take a turn or record a cooldown; seconds still to wait, or 0.

        Waits at most `busy` seconds for `_FILE_LOCK`, then at most `busy`
        seconds for the write transaction. Given `deadline` on `monotonic`'s
        clock, each of the two waits is also cut to the time left just
        before it starts, and nothing more is started once the deadline has
        passed. Given `monotonic` and `waited`,
        reports to `waited` how long the look waited for each lock, even if
        it then gave up.
        """
        # Imported here so sessions without shared pacing never need sqlite3,
        # which some Python builds leave out.
        import sqlite3  # noqa: PLC0415

        # Connecting under the lock too means a file this process is creating
        # cannot be opened by SQLite until its creating descriptor is closed;
        # mode=rw means SQLite never creates the file itself.
        _lock_file(busy, monotonic, waited, deadline)
        try:
            if deadline is not None and monotonic is not None:
                # The file lock may have used part of the admission's time.
                left = deadline - monotonic()
                if left <= 0:
                    raise ReadError("limited", _LATE)
                busy = min(busy, left)
            self._check_file()
            db = sqlite3.connect(
                self._file.as_uri() + "?mode=rw",
                uri=True,
                timeout=busy,
                isolation_level=None,
            )
        finally:
            _FILE_LOCK.release()
        try:
            if deadline is not None and monotonic is not None:
                # Checking and opening the file may have used more of it.
                left = deadline - monotonic()
                if left <= 0:
                    raise ReadError("limited", _LATE)
                if left < busy:
                    # Whole milliseconds, rounded down so the wait never
                    # passes the deadline; rounding to 6 places first absorbs
                    # float noise, a tolerance below one nanosecond.
                    ms = math.floor(round(left * 1000, 6))
                    if ms < 1:
                        raise ReadError("limited", _LATE)
                    db.execute(f"PRAGMA busy_timeout = {ms}")
            _begin(db, monotonic, waited)
            try:
                with self._lock:
                    incorporated = self._pending
                wait = self._decide(db, cooldown, incorporated)
                db.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(Exception):
                    db.execute("ROLLBACK")
                raise
        finally:
            db.close()
        with self._lock:
            # Clear only what this transaction wrote: a session on another
            # thread may have left a later cooldown it could not record.
            if self._pending == incorporated:
                self._pending = 0.0
        return wait

    def _decide(self, db: Any, cooldown: float | None, pending: float) -> float:
        # Decide and write in one transaction. A turn is never reserved for
        # later: a cooldown may be recorded while a waiter sleeps. `pending`
        # is the unrecorded cooldown this transaction writes along.
        _check_schema(db)
        row = db.execute("SELECT ready FROM pacing WHERE key = ?", (self._key,))
        found = row.fetchone()
        stored = 0.0 if found is None else found[0]
        if type(stored) is not float or not 0 <= stored < math.inf:
            raise ReadError("fatal", "Invalid stored shared pacing deadline.")
        now = self._clock()
        # Nothing is ever written further ahead than this; a later deadline
        # means the wall clock went back, and is capped rather than obeyed.
        ready = min(max(stored, pending), now + MAX_COOLDOWN_SECONDS)
        wait = 0.0
        if cooldown is not None:
            ready = max(ready, now + min(cooldown, MAX_COOLDOWN_SECONDS))
        elif ready > now:
            wait = ready - now
        else:
            ready = now + self._interval
        if found is None or ready != stored:
            db.execute(
                "INSERT OR REPLACE INTO pacing (key, ready) VALUES (?, ?)",
                (self._key, ready),
            )
            # Grant or record only what the file now holds, exactly once.
            rows = db.execute("SELECT ready FROM pacing WHERE key = ?", (self._key,))
            if rows.fetchall() != [(ready,)]:
                raise ReadError("fatal", _UNAVAILABLE)
        return wait

    def _acquire(
        self,
        monotonic: Callable[[], float],
        sleep: Callable[[float], None],
        waited: Callable[[float], None] | None = None,
    ) -> None:
        """Wait for this process's turn, or raise `ReadError` without one.

        `sleep` waits between looks; `waited`, if given, is told how long
        each look waited for `_FILE_LOCK` and for the state's write
        transaction, separately.
        """
        deadline = monotonic() + MAX_WAIT_SECONDS
        problem: ReadError | None = None
        unavailable = False
        late: float | None = None
        for _ in range(_MAX_CHECKS):
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            try:
                busy = min(_BUSY_SECONDS, remaining)
                wait = self._transact(None, busy, monotonic, waited, deadline)
            except ReadError as error:
                problem = error
            except Exception:
                unavailable = True
            if problem is not None or unavailable:
                break
            # A slow look may use up a turn, but never lets a late request out.
            if wait >= deadline - monotonic():
                late = wait
                break
            if wait <= 0:
                return
            sleep(wait)
        if problem is not None:
            raise problem
        if unavailable:
            raise ReadError("fatal", _UNAVAILABLE)
        raise ReadError("limited", _LATE, retry_after=late if late else None)

    def _defer(
        self,
        cooldown: float,
        monotonic: Callable[[], float] | None = None,
        waited: Callable[[float], None] | None = None,
    ) -> bool:
        """Record a cooldown for every session; False if it stayed local."""
        until = self._clock() + min(cooldown, MAX_COOLDOWN_SECONDS)
        with self._lock:
            self._pending = max(self._pending, until)
        try:
            self._transact(cooldown, _BUSY_SECONDS, monotonic, waited)
        except Exception:
            return False
        return True


def _lock_file(
    busy: float,
    monotonic: Callable[[], float] | None,
    waited: Callable[[float], None] | None,
    deadline: float | None = None,
) -> None:
    """Take `_FILE_LOCK` within `busy` seconds, or refuse the look.

    Given `deadline` on `monotonic`'s clock, the wait is also cut to the
    time left when it starts, and none is started once it has passed.
    Reports to `waited` only a wait that took time: the lock is normally
    free. If reporting fails, a lock taken here is released before the
    error leaves, so no later look in this process is shut out.
    """
    started = monotonic() if monotonic is not None else 0.0
    if deadline is not None and monotonic is not None:
        left = deadline - started
        if left <= 0:
            raise ReadError("limited", _LATE)
        busy = min(busy, left)
    acquired = _FILE_LOCK.acquire(timeout=busy)
    try:
        if monotonic is not None and waited is not None:
            elapsed = monotonic() - started
            if elapsed > 0:
                waited(elapsed)
    except BaseException:
        if acquired:
            _FILE_LOCK.release()
        raise
    if not acquired:
        raise ReadError("fatal", _UNAVAILABLE)


def _begin(
    db: Any,
    monotonic: Callable[[], float] | None,
    waited: Callable[[float], None] | None,
) -> None:
    """Start the write transaction, reporting the time waited for it."""
    # EXCLUSIVE, not IMMEDIATE: in rollback-journal mode IMMEDIATE takes only
    # the RESERVED lock, which a reader's SHARED lock does not block, so
    # COMMIT would wait again for that reader, a second, uncounted busy
    # timeout. Taking the exclusive lock here puts the look's only SQLite
    # lock wait inside this one timed statement and its single busy timeout;
    # the wait for `_FILE_LOCK` before it is timed separately.
    if monotonic is None or waited is None:
        db.execute("BEGIN EXCLUSIVE")
        return
    started = monotonic()
    try:
        # SQLite itself waits here, up to the busy timeout, for another
        # connection's transaction; no sleep of the session's is involved.
        db.execute("BEGIN EXCLUSIVE")
    finally:
        waited(max(0.0, monotonic() - started))


def _check_schema(db: Any) -> None:
    """Create the table in an empty file, or refuse any other schema.

    The file may hold exactly this table, with this definition, and the index
    SQLite makes for its primary key: no other table, view, trigger or index
    that could change what a write does. An incompatible file is left as is.
    """
    found = db.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
    ).fetchall()
    if not found:
        db.execute(_TABLE)
    elif found != _SCHEMA:
        raise ReadError("fatal", _UNAVAILABLE)


def _private(info: os.stat_result) -> bool:
    # Reached only on POSIX: construction refuses every other platform.
    return info.st_uid == os.geteuid() and not info.st_mode & 0o077
