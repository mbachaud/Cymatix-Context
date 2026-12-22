"""``file:`` URIs for SQLite connections."""
from __future__ import annotations

import os
from typing import Union


def sqlite_ro_uri(path: Union[str, "os.PathLike[str]"]) -> str:
    """Read-only URI for ``path``. Pass to ``sqlite3.connect(..., uri=True)``.

    ``%``, ``?`` and ``#`` are special in a URI: unescaped, SQLite decodes or
    cuts the path there and opens a different file. Nothing else is changed,
    so an ordinary path gives the same URI as before.
    """
    p = os.fspath(path)
    p = p.replace("%", "%25").replace("?", "%3f").replace("#", "%23")
    return f"file:{p}?mode=ro"
