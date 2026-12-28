"""Text styles shared by payload building and receipt checks."""

from typing import Any

FLAGS = {"bold", "italic", "strikethrough", "underline", "code"}
COLORS = {
    "gray",
    "brown",
    "orange",
    "yellow",
    "green",
    "blue",
    "purple",
    "pink",
    "red",
}
COLORS |= {c + "_background" for c in COLORS} | {"default"}

# Span styles as Notion reports them when none were requested.
REPORTED_DEFAULTS: dict[str, Any] = dict.fromkeys(sorted(FLAGS), False) | {
    "color": "default"
}
