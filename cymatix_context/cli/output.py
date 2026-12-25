"""Shared output helpers + exit-code constants for the cymatix CLI.

Every subcommand returns one of these integers from main(). Keeps the
contract testable without parsing stderr.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any

# Exit codes (see docs/archive/superpowers/plans/2026-05-11-cymatix-cli-v1.md).
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BAD_ARGS = 2          # argparse hands this out itself
EXIT_STATUS_FAIL = 3       # `cymatix status` only
EXIT_DEFERRED = 4          # `cymatix serve` and any other "not yet" subcommand


def use_utf_8_in_pipes() -> None:
    """Write UTF-8 when the output goes to a file or another program.

    On Windows Python would use the old code page there, which has no ◇ for
    the document headers and no letters for much of what a store holds. A
    console, and an encoding set with ``PYTHONIOENCODING``, are left alone.
    """
    if os.environ.get("PYTHONIOENCODING"):
        return
    for stream in (sys.stdout, sys.stderr):
        # Not there without a console, and may be replaced by an embedder.
        if hasattr(stream, "reconfigure") and not stream.isatty():
            stream.reconfigure(encoding="utf-8")


def count(text: str) -> int:
    """A number of documents for argparse. Below zero it would cut documents
    off the end of the list instead of limiting it."""
    number = int(text)
    if number < 0:
        raise ValueError(text)
    return number


def print_json(obj: Any, *, wire_format: str = "legacy") -> None:
    """Stable, machine-readable JSON output to stdout.

    sort_keys=True so the bench walker can hash deterministic output.
    """
    from ..wire import to_wire
    sys.stdout.write(json.dumps(to_wire(obj, wire_format), indent=2, sort_keys=True, default=str))
    sys.stdout.write("\n")


def print_lines(lines: list[str]) -> None:
    """TTY-friendly newline-joined output."""
    sys.stdout.write("\n".join(lines))
    sys.stdout.write("\n")


def eprint(msg: str) -> None:
    """Single-line error to stderr (no trailing newline-on-newline)."""
    sys.stderr.write(msg.rstrip() + "\n")
