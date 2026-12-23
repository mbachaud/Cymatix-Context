"""Install Cymatix for real, use it, uninstall it, and check what is left.

For throwaway machines only: it runs ``cymatix uninstall`` against the real
home folder. It refuses to start unless ``CI=true``.

    python scripts/smoke_uninstall.py

Two rounds in one fresh virtual environment: a plain install (no psutil, no
platformdirs, no keyring), then one with the ``[launcher]`` extra.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import venv
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
WINDOWS = sys.platform == "win32"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
HEALTH = "http://127.0.0.1:11437/health"


def run(cmd, cwd, *, ok=(0,), timeout=900):
    print("$", *cmd, flush=True)
    done = subprocess.run([str(c) for c in cmd], cwd=cwd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout,
                          stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    print(done.stdout[-6000:], done.stderr[-6000:], sep="\n", flush=True)
    if done.returncode not in ok:
        raise SystemExit(f"exit {done.returncode}, wanted {ok}: {cmd}")
    return done.stdout


def check(condition, message):
    if not condition:
        raise SystemExit(f"FAILED: {message}")
    print("ok:", message, flush=True)


def healthy():
    try:
        with urllib.request.urlopen(HEALTH, timeout=5) as reply:
            return json.load(reply)
    except (OSError, ValueError, urllib.error.URLError):
        return None


def start_server(scripts: Path, work: Path):
    log = open(work / "server.log", "ab")
    proc = subprocess.Popen([str(scripts / "cymatix-server")], cwd=work, stdout=log, stderr=log,
                            stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if healthy():
            return proc
        if proc.poll() is not None:
            break
        time.sleep(1)
    print((work / "server.log").read_text(encoding="utf-8", errors="replace")[-6000:])
    raise SystemExit("the server did not start")


def traces_of_us(home: Path):
    """Paths named after us in the places we write to, as a report."""
    places = [home, home / ".config", home / ".local" / "share", home / "AppData" / "Local",
              home / "AppData" / "Roaming"]
    return [p for place in places if place.is_dir() for p in place.iterdir()
            if "cymatix" in p.name.lower()]


def one_round(scripts: Path, python: Path, work: Path, home: Path) -> None:
    cymatix = scripts / "cymatix"
    store = work / "genomes" / "main" / "genome.db"
    (work / "note.md").write_text("# Tides\n\nThe moon raises two tides a day in most harbours.\n",
                                  encoding="utf-8")
    run([cymatix, "ingest", work / "note.md"], work)
    check(store.is_file(), "the store exists")

    codex, claude = home / ".codex" / "config.toml", home / ".claude.json"
    codex.parent.mkdir(exist_ok=True)
    codex.write_text('model = "x"\n\n[mcp_servers.other]\ncommand = "y"\n', encoding="utf-8")
    claude.write_text('{"theme": "dark"}', encoding="utf-8")
    run([cymatix, "mcp", "install", "--host", "codex"], work)
    run([cymatix, "mcp", "install", "--host", "claude-code", "--scope", "user", "--with-skill"], work)
    skill = home / ".claude" / "skills" / "cymatix-context"
    check("cymatix" in codex.read_text(encoding="utf-8") and skill.is_dir(), "chat hosts are set up")

    server = start_server(scripts, work)
    run([cymatix, "uninstall", "--dry-run"], work)
    check(healthy() is not None and store.is_file(), "a dry run changes nothing")

    run([cymatix, "uninstall", "--yes"], work)
    server.wait(timeout=30)
    check(healthy() is None, "the server is stopped")
    check("cymatix" not in codex.read_text(encoding="utf-8"), "the Codex entry is gone")
    check('command = "y"' in codex.read_text(encoding="utf-8"), "the other Codex server is still there")
    check(json.loads(claude.read_text(encoding="utf-8")) == {"theme": "dark", "mcpServers": {}},
          "the Claude Code entry is gone and its settings are not")
    check(not skill.exists(), "the skill is gone")
    check(not (home / ".cymatix").exists(), "~/.cymatix is gone")
    conn = sqlite3.connect(store)
    try:
        documents = conn.execute("SELECT COUNT(*) FROM genes").fetchone()[0]
    finally:
        conn.close()
    check(documents > 0, f"the store still opens and holds {documents} document(s)")

    out = run([cymatix, "uninstall", "--yes"], work)
    check("Nothing to remove" in out, "a second run finds nothing")
    out = run([cymatix, "uninstall", "--delete-data", "--yes"], work)
    check(not store.exists(), "--delete-data removes the store")
    check((work / "note.md").exists(), "the ingested file is untouched")

    # The command it prints for the package must be the right one.
    line = next(x for x in out.splitlines() if x.strip().startswith("package"))
    check(f"{python}" in line.replace('"', "") and "-m pip uninstall cymatix-context" in line,
          "the package command names this environment")
    run([python, "-m", "pip", "uninstall", "-y", "cymatix-context"], work)
    check(not list(scripts.glob("cymatix*")), "the commands are gone")
    print("left in the home folder:", *(traces_of_us(home) or ["nothing"]), sep="\n  ", flush=True)


def main() -> int:
    if os.environ.get("CI") != "true":
        print("refusing to run: this uninstalls Cymatix from the real home folder. "
              "It is for throwaway CI machines (CI=true).", file=sys.stderr)
        return 2
    home = Path.home()
    if (home / ".cymatix").exists():
        print(f"refusing to run: {home / '.cymatix'} already exists", file=sys.stderr)
        return 2
    base = Path(tempfile.mkdtemp(prefix="smoke-uninstall-")).resolve()
    env = base / "env"
    venv.create(env, with_pip=True)
    scripts = env / ("Scripts" if WINDOWS else "bin")
    python = scripts / ("python.exe" if WINDOWS else "python")
    for number, target in enumerate((str(REPO), f"{REPO}[launcher]"), 1):
        print(f"\n=== round {number}: pip install {target}", flush=True)
        work = base / f"work{number}"
        work.mkdir()
        run([python, "-m", "pip", "install", "--quiet", target], work, timeout=1800)
        one_round(scripts, python, work, home)
    shutil.rmtree(base, ignore_errors=True)
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
