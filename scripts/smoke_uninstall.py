"""Install Cymatix for real, use it, uninstall it, and check what is left.

For throwaway machines only: it runs ``cymatix uninstall`` against the real
home folder. It refuses to start unless ``CI=true``.

    python scripts/smoke_uninstall.py
    python scripts/smoke_uninstall.py --rust rust/target/debug/cymatix-rs

Two rounds in one fresh virtual environment: a plain install (no psutil, no
platformdirs, no keyring), then one with the ``[launcher]`` extra.

``--rust`` does the same with the Rust program, in a home folder of its own:
once where the install script puts it, and once after a Python version that was
uninstalled with pip alone.
"""
from __future__ import annotations

import argparse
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


def run(cmd, cwd, *, ok=(0,), timeout=900, env=None):
    print("$", *cmd, flush=True)
    done = subprocess.run([str(c) for c in cmd], cwd=cwd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout,
                          stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, env=env)
    print(done.stdout[-6000:], done.stderr[-6000:], sep="\n", flush=True)
    if done.returncode not in ok:
        raise SystemExit(f"exit {done.returncode}, wanted {ok}: {cmd}")
    return done.stdout


def check(condition, message):
    if not condition:
        raise SystemExit(f"FAILED: {message}")
    print("ok:", message, flush=True)


def healthy(url=HEALTH):
    try:
        with urllib.request.urlopen(url, timeout=5) as reply:
            return json.load(reply)
    except (OSError, ValueError, urllib.error.URLError):
        return None


def start_server(command, work: Path, url=HEALTH, env=None):
    log = open(work / "server.log", "ab")
    proc = subprocess.Popen([str(c) for c in command], cwd=work, stdout=log, stderr=log,
                            stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, env=env)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if healthy(url):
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

    server = start_server([scripts / "cymatix-server"], work)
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


# ── the Rust program ──────────────────────────────────────────────────


def user_path() -> str:
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
        try:
            return winreg.QueryValueEx(key, "Path")[0]
        except FileNotFoundError:
            return ""


def put_on_path(folder: Path) -> None:
    import winreg
    text = ";".join(p for p in (user_path(), str(folder)) if p)
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "Path", 0, winreg.REG_EXPAND_SZ, text)


def set_up_chats(program, work: Path, home: Path, env, *skill) -> tuple:
    codex, claude = home / ".codex" / "config.toml", home / ".claude.json"
    codex.parent.mkdir(exist_ok=True)
    codex.write_text('model = "x"\n\n[mcp_servers.other]\ncommand = "y"\n', encoding="utf-8")
    claude.write_text('{"theme": "dark"}', encoding="utf-8")
    run([program, "mcp", "install", "--host", "codex"], work, env=env)
    run([program, "mcp", "install", "--host", "claude-code", "--scope", "user"], work, env=env)
    run([program, *skill], work, env=env)
    folder = home / ".claude" / "skills" / "cymatix-context"
    check("cymatix" in codex.read_text(encoding="utf-8") and folder.is_dir(), "chat hosts are set up")
    return codex, claude, folder


def check_chats_are_clean(codex: Path, claude: Path, skill: Path) -> None:
    text = codex.read_text(encoding="utf-8")
    check("cymatix" not in text and 'command = "y"' in text, "only our entry is gone from the Codex settings")
    check(json.loads(claude.read_text(encoding="utf-8")) == {"theme": "dark", "mcpServers": {}},
          "only our entry is gone from the Claude Code settings")
    check(not skill.exists(), "the skill is gone")


def rust_rounds(binary: Path, base: Path) -> None:
    home, exe = base / "home", ".exe" if WINDOWS else ""
    home.mkdir()
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "LOCALAPPDATA": str(home / "AppData" / "Local"),
           "APPDATA": str(home / "AppData" / "Roaming"), "XDG_DATA_HOME": str(home / ".local" / "share")}
    env = {k: v for k, v in env.items() if not k.startswith("CYMATIX_")}
    # A Cymatix on the PATH is another install, whose things stay.
    # Python itself can lie one folder above its commands.
    places = [Path(sub) / f"{name}{exe}" for sub in (".", "Scripts", "bin") for name in ("cymatix", "cymatix-rs")]
    env["PATH"] = os.pathsep.join(p for p in env["PATH"].split(os.pathsep) if not any((Path(p) / x).exists() for x in places))
    health = "http://127.0.0.1:11442/health"
    note = "# Tides\n\nThe moon raises two tides a day in most harbours.\n"

    print("\n=== where the install script puts it", flush=True)
    work = base / "rust-work"
    work.mkdir()
    folder = home / ("AppData/Local/Programs/cymatix-cli" if WINDOWS else ".local/share/cymatix/bin")
    folder.mkdir(parents=True)
    program = folder / f"cymatix-rs{exe}"
    shutil.copy2(binary, program)
    (folder / ".cymatix-rs-install.json").write_text("{}", encoding="utf-8")
    (folder / f"cymatix-rs.old{exe}").write_text("x", encoding="utf-8")
    link = home / ".local" / "bin" / "cymatix-rs"
    if WINDOWS:
        put_on_path(folder)
    else:
        link.parent.mkdir(parents=True)
        link.symlink_to(program)
    (work / "note.md").write_text(note, encoding="utf-8")
    run([program, "ingest", work / "note.md"], work, env=env)
    store = work / "genomes" / "main" / "genome.db"
    check(store.is_file(), "the store exists")
    chats = set_up_chats(program, work, home, env, "mcp", "install-skill", "--host", "claude-code", "--scope", "user")
    server = start_server([program, "serve"], work, health, env)

    second = base / "second" / f"cymatix-rs{exe}"
    second.parent.mkdir()
    shutil.copy2(binary, second)
    other = start_server([second, "serve", "--port", "11452", "--store", base / "second" / "s.db"], work,
                         "http://127.0.0.1:11452/health", env)
    found = json.loads(run([program, "uninstall", "--dry-run", "--json"], work, env=env))
    fates = {i["label"].split(",")[0]: i["action"] for i in found["items"] if i["kind"] == "process"}
    check(fates == {f"server pid {server.pid}": "stop", f"server pid {other.pid}": "keep"}, "a second install is seen, and its server stays")
    check(str(other.pid) in found["other_install"], "and what both use would stay")
    other.kill()
    other.wait(timeout=30)

    out = run([program, "uninstall", "--yes"], work, env=env)
    server.wait(timeout=30)
    check(healthy(health) is None, "the server is stopped")
    check_chats_are_clean(*chats)
    check(not (home / ".cymatix").exists(), "~/.cymatix is gone")
    if WINDOWS:
        check(str(folder) not in user_path(), "the folder is off the PATH")
        line = next(x for x in out.splitlines() if "in PowerShell: " in x)
        run(["powershell", "-NoProfile", "-Command", line.split("in PowerShell: ", 1)[1]], work, env=env)
    check(not folder.exists() and not link.is_symlink(), "the program is gone")
    check(store.is_file() and (work / "note.md").is_file(), "the store and the ingested file are still there")
    check("Nothing to remove" in run([binary, "uninstall", "--yes"], work, env=env), "a second run finds nothing")
    run([binary, "uninstall", "--delete-data", "--yes"], work, env=env)
    check(not store.exists() and (work / "note.md").is_file(), "--delete-data removes the store and no more")

    print("\n=== after a Python version that pip took away", flush=True)
    work = base / "python-work"
    work.mkdir()
    venv.create(base / "env", with_pip=True)
    scripts = base / "env" / ("Scripts" if WINDOWS else "bin")
    python = scripts / f"python{exe}"
    run([python, "-m", "pip", "install", "--quiet", str(REPO)], work, timeout=1800, env=env)
    chats = set_up_chats(scripts / "cymatix", work, home, env, "mcp", "install-skill", "--host", "claude-code", "--scope", "user")
    server = start_server([python, "-m", "uvicorn", "cymatix_context._asgi:app", "--port", "11437"], work, env=env)
    out = run([binary, "uninstall", "--dry-run"], work, env=env)
    check("Another install was found" in out, "as long as it is there, it is another install")
    run([python, "-m", "pip", "uninstall", "-y", "cymatix-context"], work, env=env)
    run([binary, "uninstall", "--yes"], work, env=env)
    server.wait(timeout=30)
    check(healthy() is None, "its server is stopped")
    check_chats_are_clean(*chats)
    check(not (home / ".cymatix").exists(), "~/.cymatix is gone")
    check((work / "genomes" / "main" / "genome.db").is_file(), "its store is still there")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rust", type=Path, metavar="BIN", help="check this cymatix-rs instead")
    args = parser.parse_args()
    if os.environ.get("CI") != "true":
        print("refusing to run: this uninstalls Cymatix from the real home folder. "
              "It is for throwaway CI machines (CI=true).", file=sys.stderr)
        return 2
    if args.rust:
        base = Path(tempfile.mkdtemp(prefix="smoke-uninstall-")).resolve()
        rust_rounds(args.rust.resolve(), base)
        shutil.rmtree(base, ignore_errors=True)
        print("\nall checks passed")
        return 0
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
