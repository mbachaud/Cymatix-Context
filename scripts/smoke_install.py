"""Installs ``cymatix`` with the install script, uses it, and updates it.

For CI only: it runs the real scripts, which on Windows change the PATH of the
user. It builds the program twice, as 0.0.1 and as 0.0.2, with a throwaway key,
and offers both from a server on this computer.
"""
from __future__ import annotations

import http.server
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import rust_release  # noqa: E402

WINDOWS = sys.platform == "win32"
EXE = ".exe" if WINDOWS else ""
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def system() -> str:
    cpu = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}[platform.machine().lower()]
    return {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux") + f"-{cpu}"


def build(version: str, public: str, out: Path) -> Path:
    """The program with this version and this key."""
    settings = ROOT / "rust/Cargo.toml"
    text = settings.read_text(encoding="utf-8")
    try:
        settings.write_text(re.sub(r'(?m)^version = ".*"$', f'version = "{version}"', text, count=1), encoding="utf-8")
        subprocess.run(["cargo", "build", "-p", "cymatix"], cwd=ROOT / "rust", check=True,
                       env={**os.environ, "CYMATIX_RELEASE_KEY": public}, creationflags=NO_WINDOW)
    finally:
        settings.write_text(text, encoding="utf-8")
    copy = out / f"{version}{EXE}"
    shutil.copy2(ROOT / f"rust/target/debug/cymatix{EXE}", copy)
    return copy


def publish(site: Path, program: Path, version: str) -> None:
    folder = site / "download" / f"v{version}"
    rust_release.archive(program, version, system(), folder)
    rust_release.manifest(folder, version)
    shutil.rmtree(site / "latest", ignore_errors=True)
    shutil.copytree(folder, site / "latest/download")


def free_port() -> int:
    with socket.socket() as one:
        one.bind(("127.0.0.1", 0))
        return one.getsockname()[1]


def health(port: int, version: str) -> None:
    until, seen = time.monotonic() + 60, None
    while time.monotonic() < until:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as answer:
                seen = json.load(answer)["engine"]["version"]
                if seen == version:
                    return
        except OSError:
            pass
        time.sleep(0.2)
    raise SystemExit(f"the server on port {port} is {seen}, not {version}")


def main() -> int:
    if os.environ.get("CI") != "true":
        raise SystemExit("smoke_install.py runs the real install script: only in CI")
    base = Path(tempfile.mkdtemp(prefix="cymatix-smoke-")).resolve()
    home, site, work = base / "home", base / "site", base / "work"
    for folder in (home, site, work):
        folder.mkdir()
    private, public = rust_release.keypair()
    os.environ[rust_release.KEY] = private
    old, new = build("0.0.1", public, base), build("0.0.2", public, base)
    publish(site, old, "0.0.1")

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kw):
            super().__init__(*args, directory=str(site), **kw)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "LOCALAPPDATA": str(home / "local"),
           "XDG_DATA_HOME": str(home / "share"), "CYMATIX_RELEASES_URL": f"http://127.0.0.1:{server.server_address[1]}"}
    env.pop(rust_release.KEY)

    def run(*command: str, fails: bool = False) -> str:
        done = subprocess.run(command, cwd=work, env=env, capture_output=True, text=True, encoding="utf-8", timeout=300,
                              stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        print(f"$ {' '.join(command)}\n{done.stdout}{done.stderr}", flush=True)
        if (done.returncode != 0) != fails:
            raise SystemExit(f"it ended with {done.returncode}")
        return done.stdout + done.stderr

    def install(*more: str, fails: bool = False) -> str:
        if WINDOWS:
            return run("powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "scripts/install.ps1"), *more, fails=fails)
        return run("sh", str(ROOT / "scripts/install.sh"), *more, fails=fails)

    program = home / ("local/Programs/cymatix-cli/cymatix.exe" if WINDOWS else "share/cymatix/bin/cymatix")
    # A wrong hash installs nothing.
    listed = site / "latest/download/manifest.json"
    good = listed.read_bytes()  # signed as it is, line ends included
    digest = json.loads(good)["archives"][system()]["sha256"]
    listed.write_bytes(good.replace(digest.encode(), b"0" * 64))
    assert "hash" in install(fails=True) and not program.exists()
    listed.write_bytes(good)

    install()
    assert run(str(program), "--version").strip() == "cymatix 0.0.1"
    assert sorted(p.name for p in program.parent.iterdir()) == [".cymatix-install.json", program.name]
    if WINDOWS:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            assert str(program.parent) in winreg.QueryValueEx(key, "Path")[0]
    else:
        assert (home / ".local/bin/cymatix").resolve() == program

    port = free_port()
    serving = subprocess.Popen([str(program), "serve", "--port", str(port), "--store", str(work / "store.db")], cwd=work, env=env,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
    try:
        health(port, "0.0.1")
        assert "newest" in run(str(program), "update", "--yes")
        publish(site, new, "0.0.2")
        assert "0.0.2" in run(str(program), "update", "--check")
        assert "--yes" in run(str(program), "update", fails=True)
        run(str(program), "update", "--yes")
        assert run(str(program), "--version").strip() == "cymatix 0.0.2"
        health(port, "0.0.2")
        # Again over what is there, while it runs, and an older one by name.
        install("--version" if not WINDOWS else "-Version", "0.0.1")
        assert run(str(program), "--version").strip() == "cymatix 0.0.1"
    finally:
        serving.kill()
        serving.wait()
        # The update started another one, by hand of this program.
        end_programs_in(program.parent)

    # The wheel holds only the program, and update leaves it to pip.
    wheel = rust_release.wheel(new, "0.0.2", system(), base)
    venv = base / "venv"
    run(sys.executable, "-m", "venv", str(venv))
    scripts = venv / ("Scripts" if WINDOWS else "bin")
    run(str(scripts / f"python{EXE}"), "-m", "pip", "install", "--no-index", str(wheel))
    assert run(str(scripts / f"cymatix{EXE}"), "--version").strip() == "cymatix 0.0.2"
    assert "pip install --upgrade" in run(str(scripts / f"cymatix{EXE}"), "update", "--yes")
    print("installed, served, updated, and installed again")
    return 0


def end_programs_in(folder: Path) -> None:
    """Only those of this test: others on this computer can have the same name."""
    import psutil

    for process in psutil.process_iter(["exe"]):
        try:
            if process.info["exe"] and Path(process.info["exe"]).resolve().parent == folder.resolve():
                process.kill()
                process.wait(timeout=30)
        except psutil.Error:
            continue


if __name__ == "__main__":
    raise SystemExit(main())
