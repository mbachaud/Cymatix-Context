"""`cymatix bench` — launch or open the EnterpriseRAG-Bench UI in the Cymatix Launcher.

Opens the Launcher dashboard directly on the ``#benchmark`` tab (which is also
rendered natively inside the Desktop shell). Sets ``CYMATIX_DISABLE_LEARN=1``
before spawning so benchmark queries do not contaminate the knowledge store.
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import webbrowser
from typing import List, Optional

from . import output
from .dispatcher import invoked_prog

DEFAULT_LAUNCHER_HOST = "127.0.0.1"
DEFAULT_LAUNCHER_PORT = 11438


def _is_port_open(host: str, port: int, timeout_s: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"{invoked_prog()} bench",
        description=(
            "Open the EnterpriseRAG-Bench harness UI in the Cymatix Launcher "
            "(starts the launcher if it is not already listening)."
        ),
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_LAUNCHER_HOST,
        help=f"Launcher bind host (default: {DEFAULT_LAUNCHER_HOST}).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_LAUNCHER_PORT,
        help=f"Launcher port (default: {DEFAULT_LAUNCHER_PORT}).",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not open a web browser automatically.",
    )
    return parser


def run(argv: List[str]) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    url = f"http://{args.host}:{args.port}/#benchmark"

    if _is_port_open(args.host, args.port):
        print(f"Cymatix Launcher already listening at {url}")
        if not args.no_browser:
            webbrowser.open(url)
        return output.EXIT_OK

    # Prevent learning/coactivation mutations during benchmark sessions.
    os.environ.setdefault("CYMATIX_DISABLE_LEARN", "1")

    try:
        from ..launcher import app as launcher_app
    except ImportError as exc:
        print(
            f"error: launcher extra is required for `cymatix bench` ({exc}). "
            'Install with: pip install "cymatix-context[launcher]"',
            file=sys.stderr,
        )
        return output.EXIT_ERROR

    launcher_argv: List[str] = ["--host", args.host, "--port", str(args.port)]
    if args.no_browser:
        launcher_argv.append("--no-browser")
    prev_argv = sys.argv
    try:
        sys.argv = ["cymatix-launcher", *launcher_argv]
        launcher_app.main()
    finally:
        sys.argv = prev_argv
    return output.EXIT_OK
