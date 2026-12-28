"""Sending one request: budget, pacing, attempts, retries and accounting.

The reader's request loop, kept apart from the endpoints that use it. It is
a base class of `Reader`; writers send through a reader, so reads and writes
share it.
"""

import logging
import math
from collections.abc import Callable

# A cycle by design: `_reader` defines `Reader(Sender)`. The module object is
# only looked up when annotations are evaluated, after both have loaded, so
# `typing.get_type_hints(Reader)` resolves these names.
from notion_core import _failures, _reader, _requests
from notion_core._errors import ReadError

logger = logging.getLogger("notion_core")

_RETRYABLE = frozenset({"limited", "transient"})

# The longest wait between attempts, from Retry-After or backoff. A longer
# Retry-After is not waited for: the error is raised with `retry_after`.
_MAX_WAIT_SECONDS = 30.0


def backoff_cap(attempt: int) -> float:
    """The longest backoff after failed attempt `attempt`: 1, 2, 4, 8, 16, 30.

    The exponent is capped before the power is taken, so a long run of
    attempts cannot overflow a float.
    """
    return min(_MAX_WAIT_SECONDS, 2.0 ** min(attempt - 1, 5))


class Sender:
    """The request loop of a `Reader`; see that class for the attributes."""

    _token: str
    _settings: "_reader.Settings"
    _runtime: "_reader._Runtime"
    _state: _requests.State
    _on_rate_limit: Callable[[], None] | None

    def _ensure_open(self) -> None:
        raise NotImplementedError("Reader defines _ensure_open.")

    def _send(self, call: Callable[[], object]) -> object:
        """Send one read, retrying what can be retried."""
        attempt = 1
        while True:
            self._ensure_open()
            self._prepare()
            outcome = self._attempt(call, attempt)
            if not isinstance(outcome, _failures.Failure):
                return outcome
            error, wait = outcome
            if error.kind not in _RETRYABLE or attempt >= self._settings.max_attempts:
                raise error
            if wait is None:
                delay = backoff_cap(attempt) * self._runtime.random()
            elif wait <= _MAX_WAIT_SECONDS:
                delay = wait
            else:
                raise error
            if not self._state.has_budget():
                # Nothing more would be sent, so nothing more is waited for.
                self._state.refused += 1
                error.add_note("Not retried: the request budget is used up.")
                raise error
            logger.info(
                "Notion read failed (%s, %s), attempt %d of %d; retry backoff %.2f s.",
                error.kind,
                f"status {error.status}" if error.status else "no status",
                attempt,
                self._settings.max_attempts,
                delay,
            )
            self._wait(delay)
            attempt += 1

    def _prepare(self) -> None:
        """Everything before an attempt: budget, session and shared pacing.

        Raises `ReadError` if the attempt may not be sent. Nothing has been
        sent then, for a read or a write.
        """
        refusal = self._state.refusal()
        if refusal is not None:
            raise refusal
        self._pace()
        pacer = self._state.pacer
        if pacer is not None:
            try:
                pacer._acquire(self._runtime.monotonic, self._wait, self._waited)
            except ReadError:
                self._state.refused += 1
                raise

    def _attempt(self, call: Callable[[], object], attempt: int = 1) -> object:
        # A failure is returned, not raised, and classified only after the
        # handler has ended. Nothing raised from here on can carry the SDK or
        # httpx error as its context: those hold Notion's message text and
        # the request. The caller raises the ReadError, also outside.
        state = self._state
        state.started()
        begun = self._observed_start()
        failed: Exception | None = None
        result: object = None
        try:
            result = call()
        except Exception as error:
            failed = error
        finally:
            ended = self._runtime.monotonic()
            state.last_request = ended
        duration = 0.0 if begun is None else ended - begun
        if failed is None:
            # Signal bulk before read or write validation can reject the receipt.
            limited = _requests.is_limited(None, result)
            if limited and self._on_rate_limit is not None:
                self._on_rate_limit()
            state.ended(attempt, duration, None, limited=limited)
            return result
        failure = self._classify(failed)
        failure = self._share_cooldown(failure)
        state.ended(
            attempt,
            duration,
            failure.error,
            limited=_requests.is_limited(failure.error, None),
        )
        return failure

    def _observed_start(self) -> float | None:
        # Read only for an observer, and never allowed to stop the request:
        # without one, the clock is consulted exactly as before.
        if self._state.observer is None:
            return None
        try:
            return self._runtime.monotonic()
        except Exception:
            return None

    def _share_cooldown(self, failure: _failures.Failure) -> _failures.Failure:
        pacer = self._state.pacer
        if pacer is None or failure.error.kind != "limited" or failure.wait is None:
            return failure
        if pacer._defer(failure.wait, self._runtime.monotonic, self._waited):
            return failure
        # The other sessions cannot see this cooldown: do not retry into it.
        failure.error.add_note("The shared cooldown could not be recorded.")
        return _failures.Failure(failure.error, math.inf)

    def _classify(self, error: Exception) -> _failures.Failure:
        # A bug or an odd answer while classifying becomes a fatal ReadError
        # naming only the type, built outside the handler.
        problem: str | None = None
        try:
            return _failures.classify(error, self._runtime.now, self._token)
        except Exception as unexpected:
            problem = type(unexpected).__name__
        message = f"Classifying a failed Notion read failed ({problem})."
        return _failures.Failure(ReadError("fatal", message), None)

    def _pace(self) -> None:
        interval = self._settings.min_interval_seconds
        last = self._state.last_request
        if interval and last is not None:
            wait = interval - (self._runtime.monotonic() - last)
            if wait > 0:
                self._wait(wait)

    def _wait(self, seconds: float) -> None:
        self._runtime.sleep(seconds)
        self._waited(seconds)

    def _waited(self, seconds: float) -> None:
        # Sleeps, and the time shared pacing waited for its state's lock.
        self._state.waited += seconds
