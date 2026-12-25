"""Private output files and spreadsheet-safe CSV cells for reports that contain CRM record data.

Two independent protections, both applied only at the export boundary:

* ``ensure_private_directory`` / ``open_private_text``: new directories are created ``0700`` and report files
  ``0600`` from the moment they exist (no umask dependence and no "create then chmod" window). Files are opened
  with ``O_NOFOLLOW`` so a symlink planted at the target path is refused instead of followed.
* ``csv_safe``: neutralises CSV/formula injection. A text cell whose first meaningful character is ``=``, ``+``,
  ``-`` or ``@`` is prefixed with a single quote so spreadsheet applications show it as text. Matching and
  in-memory data are never altered; only the string written to the CSV file changes.
"""

from __future__ import annotations

import os
import unicodedata
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import IO, Any

PRIVATE_DIRECTORY_MODE = 0o700
PRIVATE_FILE_MODE = 0o600

_FORMULA_CHARACTERS = frozenset("=+-@")
_ESCAPE_PREFIX = "'"


def ensure_private_directory(path: str | Path) -> Path:
    """Create ``path`` (and missing parents) and return it.

    A directory that is created here gets mode ``0700``. A directory that already exists keeps its mode: the
    caller may have chosen it, and report files inside it are private regardless.
    """
    directory = Path(path)
    if not directory.is_dir():
        directory.mkdir(mode=PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
        # Parent creation and umask handling differ by platform; make the leaf exact.
        os.chmod(directory, PRIVATE_DIRECTORY_MODE)
    return directory


def open_private_text(
    path: str | Path,
    *,
    exclusive: bool,
    newline: str | None = None,
) -> IO[str]:
    """Open ``path`` for UTF-8 text writing as a ``0600`` file.

    ``exclusive=True`` refuses to touch an existing path (``FileExistsError``). ``exclusive=False`` truncates
    an existing regular file and tightens it to ``0600``. Symlinks are never followed.
    """
    flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if exclusive else os.O_TRUNC)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, PRIVATE_FILE_MODE)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, PRIVATE_FILE_MODE)
        return os.fdopen(descriptor, "w", encoding="utf-8", newline=newline)
    except BaseException:
        os.close(descriptor)
        raise


def _ignorable(character: str) -> bool:
    """Whitespace and invisible/control characters that a spreadsheet may skip before a formula."""
    return character.isspace() or unicodedata.category(character) in {"Cc", "Cf"}


def csv_safe(value: Any) -> Any:
    """Return ``value`` ready to be written to a CSV cell.

    Only ``str`` values can be changed. A string is prefixed with ``'`` when, after any leading whitespace
    or control/format characters, its first character is ``=``, ``+``, ``-`` or ``@`` (including full-width
    and other compatibility forms that normalise to one of them). Numbers, booleans and ``None`` are returned
    unchanged, so genuine numeric cells such as a negative score stay numeric.
    """
    if not isinstance(value, str):
        return value
    for character in value:
        if _ignorable(character):
            continue
        if (
            character in _FORMULA_CHARACTERS
            or unicodedata.normalize("NFKC", character) in _FORMULA_CHARACTERS
        ):
            return _ESCAPE_PREFIX + value
        return value
    return value


def csv_safe_row(row: Iterable[Any]) -> list[Any]:
    return [csv_safe(value) for value in row]


def csv_safe_mapping(row: Mapping[str, Any]) -> dict[str, Any]:
    return {key: csv_safe(value) for key, value in row.items()}
