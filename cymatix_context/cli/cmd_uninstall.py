"""`cymatix uninstall` — take Cymatix off this machine.

Shows everything it found and what will happen to it, asks, does it, then
looks again. Knowledge stores, vault exports, packet traces and settings are
kept unless ``--delete-data`` is given. The Python package itself is left to
the user: a program can't reliably delete itself on Windows.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Tuple

from . import output
from .dispatcher import invoked_prog

if TYPE_CHECKING:
    from ..config import CymatixConfig
    from ..lifecycle.footprint import Footprint, Item

_HEADINGS = (("stop", "Stop"), ("remove", "Remove"), ("keep", "Keep"),
             ("unchecked", "Could not check"), ("manual", "Do yourself"))
_KIND_NAMES = {"mcp": "MCP entry", "host-plugin": "chat plugin", "trace": "traces"}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"{invoked_prog()} uninstall",
        description="Remove Cymatix from this machine. Knowledge stores, vault exports and "
                    "settings are kept unless you pass --delete-data.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Show the plan and change nothing.")
    parser.add_argument("--yes", action="store_true", help="Go ahead without asking.")
    parser.add_argument("--delete-data", action="store_true",
                        help="Also delete the knowledge stores, packet traces and vault exports listed.")
    parser.add_argument("--workspace", action="append", default=[], metavar="PATH",
                        help="Also check this project for MCP entries (repeatable).")
    parser.add_argument("--json", action="store_true",
                        help="Machine-readable output (needs --dry-run or --yes).")
    return parser


def _interactive() -> bool:
    return bool(sys.stdin and sys.stdin.isatty())


def _load_config() -> Tuple["CymatixConfig", str]:
    """The config, and why it can't be trusted ('' when it can)."""
    from ..config import CymatixConfig, config_source, load_config
    try:
        cfg = load_config()
    except Exception as exc:  # noqa: BLE001 - any bad value; defaults still find our own files
        return CymatixConfig(), str(exc)
    source = config_source()
    return cfg, str(source.get("error", "unreadable")) if source.get("status") == "malformed" else ""


# ── the plan ──────────────────────────────────────────────────────────


def _row(item: "Item") -> str:
    from ..launcher.genome_registry import format_bytes
    name, text = _KIND_NAMES.get(item.kind, item.kind), item.label
    first, _, rest = text.partition(" ")
    if item.kind == "process" or first in ("backup", "inbox"):
        name, text = first, rest
    elif text.startswith(name + " "):
        text = text[len(name) + 1:]
    if item.size:
        text += f", {format_bytes(item.size)}"
    if item.reason:
        text += f"  ({item.reason})"
    return f"  {name:<12} {text}"


def _rows(items: List["Item"]) -> List[str]:
    """One line each, but chat-started processes share one: there can be dozens."""
    from ..lifecycle.processes import CymatixProc
    chats = [i for i in items if isinstance(i.ref, CymatixProc) and i.ref.kind == "mcp"]
    if len(chats) < 3:
        return [_row(i) for i in items]
    pids = ", ".join(str(i.ref.pid) for i in chats)
    line = f"  {'mcp':<12} {len(chats)} processes started by chat apps: pids {pids}"
    return [line, *(_row(i) for i in items if i not in chats)]


def _plan(fp: "Footprint") -> List[str]:
    lines: List[str] = []
    for action, heading in _HEADINGS:
        items = [i for i in fp.items if i.action == action]
        if items:
            lines += [heading, *_rows(items)]
    lines.append("")
    if fp.other_install:
        lines.append(f"Another install was found ({fp.other_install}), so what both use is kept.")
    else:
        lines.append("A second Python environment with Cymatix can't be detected unless it is "
                     "running. Both would share the files above.")
    lines.append("Stores created from other folders are not listed.")
    return lines


def _as_json(fp: "Footprint") -> Dict[str, Any]:
    return {
        "items": [{"kind": i.kind, "label": i.label, "action": i.action,
                   "paths": [str(p) for p in i.paths], "size": i.size, "reason": i.reason,
                   "blocking": i.blocking} for i in fp.items],
        "other_install": fp.other_install,
    }


# ── asking ────────────────────────────────────────────────────────────


def _ask(prompt: str) -> str:
    try:
        return input(prompt)
    except (EOFError, KeyboardInterrupt):
        print()
        return ""


def _confirmed(delete_data: bool) -> bool:
    if _ask("Continue? [y/N] ").strip().lower() not in ("y", "yes"):
        return False
    return not delete_data or _ask(
        "Type delete to permanently delete the data listed above: ").strip() == "delete"


def run(argv: List[str]) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.json and not (args.dry_run or args.yes):
        parser.error("--json needs --dry-run or --yes")

    from ..lifecycle import footprint, install_kind, roots as roots_mod, uninstall

    config, broken = _load_config()
    if broken and args.delete_data:
        output.eprint(f"cymatix.toml could not be read ({broken}). Its defaults could name the "
                      "wrong store, so --delete-data was refused. Fix the file and try again.")
        return output.EXIT_ERROR
    roots, kind = roots_mod.real_roots(), install_kind.detect_current()
    workspaces = [Path(os.path.abspath(w)) for w in args.workspace]

    def collect() -> "Footprint":
        return footprint.collect(roots, config=config, kind=kind, delete_data=args.delete_data,
                                 workspaces=workspaces)

    fp = collect()
    if not args.json:
        output.print_lines(_plan(fp))
    if args.dry_run:
        if args.json:
            output.print_json(_as_json(fp))
        return output.EXIT_OK

    work = any(i.action in ("stop", "remove") for i in fp.items)
    if work and not args.yes:
        if not _interactive():
            output.eprint("Nothing changed: pass --yes to go ahead.")
            return output.EXIT_BAD_ARGS
        if not _confirmed(args.delete_data):
            print("Nothing changed.")
            return output.EXIT_ERROR

    report = uninstall.execute(fp, recollect=collect, on_step=output.eprint if args.json else print)
    code = output.EXIT_ERROR if report.exit_code() else output.EXIT_OK
    if args.json:
        output.print_json({**_as_json(fp), "done": report.done, "failed": report.failed})
        return code
    _summary(report, work)
    return code


def _summary(report: Any, work: bool) -> None:
    print()
    if not work:
        print("Nothing to remove.")
    if report.failed:
        output.eprint("Not finished. These steps failed:")
        for line in report.failed:
            output.eprint(f"  {line}")
    for item in report.unchecked:
        if item.blocking:
            output.eprint(f"Could not check: {item.label} ({item.reason})")
    if any("cymatix-context" in line and line.startswith("removed") for line in report.done):
        print("Restart your chat apps so they stop looking for Cymatix.")
    if report.manual:
        output.print_lines(["Do yourself", *(_row(i) for i in report.manual)])
