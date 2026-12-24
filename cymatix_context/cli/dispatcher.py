"""Top-level argparse dispatcher for `cymatix <subcommand>`.

Subcommands are registered via add_parser; each one points at a
``cmd_*.run(args)`` callable that returns an integer exit code.

This module deliberately does NOT import the heavy retrieval stack at
module-load time — subcommand modules import their dependencies lazily
inside ``run()`` so `cymatix --help` stays sub-100ms cold-start.
"""
from __future__ import annotations

import argparse
import logging
import ntpath
import os
import sys
from typing import Callable, Optional

from . import output


def invoked_prog(default: str = "cymatix") -> str:
    """The console-script name this process was invoked as.

    Derived from argv[0] so each alias (`cymatix`, deprecated `cymatix`,
    `cymatix-status`, ...) shows itself in --help / usage / error output
    instead of a hardcoded brand. Subcommand parsers compose it as
    ``f"{invoked_prog()} query"``.

    Splits via ``ntpath.basename`` (handles both ``/`` and ``\\``) so a
    Windows-style argv[0] — Git Bash shims, cross-platform tests —
    resolves identically on every OS; ``pathlib.Path.stem`` treats a
    backslash as a filename character on POSIX.
    """
    argv0 = sys.argv[0] if sys.argv else ""
    if not argv0:
        return default
    return os.path.splitext(ntpath.basename(argv0))[0] or default


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=invoked_prog(),
        description=(
            "Cymatix Context CLI — cold-start retrieval over a local genome. "
            "See `cymatix <subcommand> --help` for details."
        ),
    )
    sub = parser.add_subparsers(dest="subcommand", metavar="<subcommand>")

    # Each cmd module owns its own argparse population; we only declare
    # the subcommand stub here so --help lists it.
    sub.add_parser(
        "query",
        help="Run one retrieval pipeline pass over the genome and print the result.",
    )
    sub.add_parser(
        "packet",
        help="Build a freshness-labeled agent-safe evidence bundle.",
    )
    sub.add_parser(
        "refresh-targets",
        help="Reread plan only — refresh_targets without evidence items.",
    )
    sub.add_parser(
        "document",
        help="Inspect a single document (`cymatix document get|preview <id>`).",
    )
    sub.add_parser(
        "gene",
        help="Legacy alias of `document` (still fully supported).",
    )
    sub.add_parser(
        "neighbors",
        help="Kept for compatibility: always empty (SEMA removed, #593).",
    )
    sub.add_parser(
        "ingest",
        help="Add a file (or directory of files) to the genome.",
    )
    sub.add_parser(
        "status",
        help="Check whether the genome + config + (optional) server are healthy.",
    )
    sub.add_parser(
        "diag",
        help="Diagnostic introspection (e.g. `cymatix diag corpus`).",
    )
    sub.add_parser(
        "config",
        help="Inspect effective configuration (`cymatix config show`).",
    )
    sub.add_parser(
        "mcp",
        help="List lanes / point a chat host's MCP config at one (`cymatix mcp install`).",
    )
    sub.add_parser(
        "compare",
        help="Run the same queries against two lanes and write a diff receipt.",
    )
    sub.add_parser(
        "bench",
        help="Open the EnterpriseRAG-Bench harness UI in the Cymatix Launcher.",
    )
    sub.add_parser(
        "trace",
        help="Packet trace tools (`cymatix trace export`).",
    )
    sub.add_parser(
        "serve",
        help="(DEFERRED in v1 — run the HTTP proxy via `cymatix-server`)",
    )
    sub.add_parser(
        "plugins",
        help="List installed add-ons (`cymatix plugins list`).",
    )
    sub.add_parser(
        "uninstall",
        help="Remove Cymatix from this machine (`--dry-run` shows the plan; stores are kept).",
    )

    return parser


# Names owned by core; plugins can never claim these.
BUILTIN_COMMANDS = frozenset({
    "query", "packet", "refresh-targets", "document", "gene", "neighbors",
    "ingest", "status", "diag", "config", "mcp", "compare", "bench", "trace",
    "serve", "plugins", "uninstall",
})


def _resolve(name: str) -> Optional[Callable[[list[str]], int]]:
    """Lazy-load the cmd module so unused subcommands don't pay import cost."""
    if name == "query":
        from . import cmd_query
        return cmd_query.run
    if name == "packet":
        from . import cmd_packet
        return cmd_packet.run
    if name == "refresh-targets":
        from . import cmd_refresh_targets
        return cmd_refresh_targets.run
    if name in ("document", "gene"):
        from . import cmd_gene
        return cmd_gene.run
    if name == "neighbors":
        from . import cmd_neighbors
        return cmd_neighbors.run
    if name == "ingest":
        from . import cmd_ingest
        return cmd_ingest.run
    if name == "status":
        from . import cmd_status
        return cmd_status.run
    if name == "diag":
        from . import cmd_diag
        return cmd_diag.run
    if name == "config":
        from . import cmd_config
        return cmd_config.run
    if name == "mcp":
        from . import cmd_mcp
        return cmd_mcp.run
    if name == "compare":
        from . import cmd_compare
        return cmd_compare.run
    if name == "bench":
        from . import cmd_bench
        return cmd_bench.run
    if name == "trace":
        from . import cmd_trace
        return cmd_trace.run
    if name == "serve":
        from . import cmd_serve
        return cmd_serve.run
    if name == "plugins":
        from . import cmd_plugins
        return cmd_plugins.run
    if name == "uninstall":
        from . import cmd_uninstall
        return cmd_uninstall.run
    return None


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    # When called as an installed entry point (no explicit argv), read from
    # sys.argv[1:] — the standard Python CLI convention.
    if argv is None:
        argv = sys.argv[1:]
        output.use_utf_8_in_pipes()

    # No args → print usage to stderr and exit 1.
    if not argv:
        parser.print_help(file=sys.stderr)
        return output.EXIT_ERROR

    # A non-builtin first token may be a command contributed by a plugin.
    # Discovery happens only here (and in `cymatix plugins`), so builtin
    # commands never pay for it.
    if argv[0] not in BUILTIN_COMMANDS and not argv[0].startswith("-"):
        from .cmd_plugins import plugin_cli_commands

        try:
            plugin_cmd = plugin_cli_commands(set(BUILTIN_COMMANDS)).get(argv[0])
        except Exception:  # noqa: BLE001 - discovery must never break the CLI
            logging.getLogger(__name__).warning(
                "plugin discovery failed; continuing without plugins", exc_info=True
            )
            plugin_cmd = None
        if plugin_cmd is not None:
            return plugin_cmd(argv[1:])

    # Let argparse handle top-level flags (--help → SystemExit(0); unknown
    # subcommand → SystemExit(2); future --version / --verbose work as
    # declared on the parser). Only parse the first token to keep
    # subcommand-specific flags untouched.
    parsed = parser.parse_args(argv[:1])
    sub_name = parsed.subcommand
    if sub_name is None:
        parser.print_help(file=sys.stderr)
        return output.EXIT_ERROR

    runner = _resolve(sub_name)
    if runner is None:
        # Defensive — argparse should have errored above on unknown choices.
        return output.EXIT_BAD_ARGS

    return runner(argv[1:])
