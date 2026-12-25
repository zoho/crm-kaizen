"""Sanitising of server-provided text before it is placed in exceptions."""

from __future__ import annotations

import re
from typing import Iterable

REDACTED = "[redacted]"
_MIN_SECRET_LENGTH = 6
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def sanitize_text(
    value: object,
    *,
    max_length: int = 200,
    secrets: Iterable[str] = (),
) -> str:
    """Return a single-line, length-limited string with known secrets removed.

    Secrets are redacted before truncation so a cut can never leave a partial
    secret behind.
    """
    text = value if isinstance(value, str) else ""
    for secret in secrets:
        if len(secret) >= _MIN_SECRET_LENGTH:
            text = text.replace(secret, REDACTED)
    text = " ".join(_CONTROL_CHARACTERS.sub(" ", text).split())
    if len(text) > max_length:
        text = text[: max_length - 1] + "…"
    return text
