"""`pip install -U` over the last Python version, while its server runs.

    python scripts/smoke_pip_upgrade.py cymatix_context-*.whl

In a virtual environment and a home of its own, so it touches nothing else.
Needs PyPI for the old version.
"""
from __future__ import annotations

import argparse
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
import venv
from pathlib import Path

LAST_PYTHON = "cymatix-context==0.15.0"
WINDOWS = sys.platform == "win32"
EXE = ".exe" if WINDOWS else ""
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
GONE = ("cymatix-server", "cymatix-launcher", "cymatix-status", "cymatix-vault")
QUESTION = "How many tides a day are there?"


def rows(store: Path) -> list[tuple]:
    conn = sqlite3.connect(store)
    try:
        return conn.execute("SELECT gene_id, content FROM genes ORDER BY gene_id").fetchall()
    finally:
        conn.close()


def until_healthy(port: int) -> None:
    until = time.monotonic() + 120
    while time.monotonic() < until:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5):
                return
        except OSError:
            time.sleep(0.3)
    raise SystemExit("the old server does not answer")


def upgrade(wheel: Path, base: Path) -> None:
    home, work = base / "home", base / "work"
    home.mkdir()
    work.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith("CYMATIX_")}
    env.update(HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home / "local"), XDG_DATA_HOME=str(home / "share"),
               PYTHONUTF8="1")
    venv.create(base / "env", with_pip=True)
    scripts = base / "env" / ("Scripts" if WINDOWS else "bin")

    def run(*command: object) -> str:
        done = subprocess.run([str(part) for part in command], cwd=work, env=env, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=600, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        print(f"$ {' '.join(map(str, command))}\n{done.stdout}{done.stderr}", flush=True)
        if done.returncode:
            raise SystemExit(f"it ended with {done.returncode}")
        return done.stdout

    python, program = scripts / f"python{EXE}", scripts / f"cymatix{EXE}"
    run(python, "-m", "pip", "install", "--quiet", LAST_PYTHON)
    (work / "note.md").write_text("# Tides\n\nThe moon raises two tides a day in most harbours.\n", encoding="utf-8")
    run(program, "ingest", "note.md")
    assert "two tides" in run(program, "query", QUESTION)
    store = work / "genomes" / "main" / "genome.db"
    before = rows(store)
    assert before and all((scripts / f"{name}{EXE}").exists() for name in GONE)

    with socket.socket() as one:
        one.bind(("127.0.0.1", 0))
        port = one.getsockname()[1]
    server = subprocess.Popen([str(python), "-m", "uvicorn", "cymatix_context._asgi:app", "--port", str(port)], cwd=work, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
    try:
        until_healthy(port)
        # Forced, for between two releases the version is still the old one.
        run(python, "-m", "pip", "install", "--no-index", "--upgrade", "--force-reinstall", wheel)
        run(program, "--version")
        assert not [name for name in GONE if (scripts / f"{name}{EXE}").exists()], "commands of the old version are still there"
        assert "two tides" in run(program, "query", QUESTION), "with the old server still running"
    finally:
        if WINDOWS:  # the command only starts Python, which is the server
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(server.pid)], capture_output=True, creationflags=NO_WINDOW)
        server.kill()
        server.wait(timeout=30)
    assert "two tides" in run(program, "query", QUESTION)
    assert rows(store) == before, "the store has other documents now"
    print("pip replaced the old version, and the store is the same")


def main() -> int:
    sys.stdout.reconfigure(errors="backslashreplace")  # Windows prints in an old encoding when nobody watches
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("wheel", type=Path)
    base = Path(tempfile.mkdtemp(prefix="cymatix-upgrade-")).resolve()
    try:
        upgrade(parser.parse_args().wheel.resolve(), base)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
