"""The one exception the package raises for a failed read."""

from typing import Literal

Kind = Literal[
    "invalid",
    "denied",
    "missing",
    "blocked",
    "limited",
    "transient",
    "incomplete",
    "malformed",
    "closed",
    "fatal",
]


class ReadError(Exception):
    """A read failed. `kind` says why, and whether trying again can help.

    - `kind`: one of `invalid`, `denied`, `missing`, `blocked`, `limited`,
      `transient`, `incomplete`, `malformed`, `closed`, `fatal`.
    - `status`: the HTTP status Notion answered with, or None.
    - `code`: Notion's error code, such as `object_not_found`, or None. Only
      codes Notion documents are kept; any other value is dropped.
    - `retry_after`: seconds Notion asked to wait before trying again, or None.

    The message is written by this package. It never interpolates the token
    or copies the text of Notion's error message, and the exception never
    chains to the SDK or httpx error it was made from: those carry Notion's
    message text. It pickles and copies like any exception.
    """

    def __init__(
        self,
        kind: Kind,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        # Both positional arguments go into `args`, which is what pickle and
        # copy pass back to the constructor; the keywords travel in __dict__.
        super().__init__(kind, message)
        self.kind: Kind = kind
        self.status = status
        self.code = code
        self.retry_after = retry_after

    def __str__(self) -> str:
        return str(self.args[1])

    def __repr__(self) -> str:
        return (
            f"ReadError(kind={self.kind!r}, status={self.status!r}, "
            f"code={self.code!r}, retry_after={self.retry_after!r})"
        )
