"""The error every write raises, and how a failed send becomes one.

`WriteError` is public as `notion_core.writes.WriteError`.
"""

from typing import Literal

from notion_core._errors import Kind, ReadError

_Outcome = Literal["not_sent", "rejected", "unknown"]


class WriteError(Exception):
    """Check outcome before kind: an unknown write may have succeeded."""

    __module__ = "notion_core.writes"

    def __init__(
        self,
        kind: Kind | Literal["cleanup"],
        outcome: _Outcome,
        *,
        status: int | None = None,
        code: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(kind, outcome)
        self.kind = kind
        self.outcome = outcome
        self.status = status
        self.code = code
        self.retry_after = retry_after
        self.stage: str | None = None
        self.upload_id: str | None = None
        self.part_number: int | None = None

    def __str__(self) -> str:
        if self.kind == "cleanup":
            return "Closing the writer failed. Do not repeat prior writes."
        return f"Notion write: {self.outcome} ({self.kind})."


def write_failure(error: ReadError) -> WriteError:
    # The single-attempt classifier has already dropped provider text and
    # unrecognised codes. Even a rate limit on a 5xx cannot prove rejection.
    status = error.status
    rejected = status is not None and 400 <= status < 500 and status != 408
    kind = error.kind
    if error.code == "rate_limited" and kind != "blocked":
        kind = "limited"
    failure = WriteError(
        kind,
        "rejected" if rejected else "unknown",
        status=status,
        code=error.code,
        retry_after=error.retry_after,
    )
    # Only this package's own notes, such as an unrecorded shared cooldown.
    for note in getattr(error, "__notes__", ()):
        failure.add_note(note)
    return failure
