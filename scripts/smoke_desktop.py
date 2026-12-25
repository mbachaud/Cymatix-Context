"""Packages the desktop app, installs it, uses it, updates it and removes it.

    python scripts/smoke_desktop.py                      # Windows and Linux: all of it
    python scripts/smoke_desktop.py --only-start FOLDER  # an unpacked app: starts it and looks, installs nothing

The whole run is for throwaway machines only (CI=true): on Windows it runs the
real installer and uninstaller. Needs ``npm ci`` and ``npm run build:engine`` in
``desktop/``, and on Linux a screen, such as that of ``xvfb-run -a``.
``--only-start`` keeps to folders and ports of its own. ``--pictures FOLDER`` keeps
pictures of the window.
"""
from __future__ import annotations

import argparse
import functools
import http.server
import json
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DESKTOP = ROOT / "desktop"
WINDOWS, MAC = sys.platform == "win32", sys.platform == "darwin"
EXE = ".exe" if WINDOWS else ""
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def check(condition, message):
    if not condition:
        raise SystemExit(f"FAILED: {message}")
    print("ok:", message, flush=True)


def free_port() -> int:
    with socket.socket() as one:
        one.bind(("127.0.0.1", 0))
        return one.getsockname()[1]


def get(url: str, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data, {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=15) as answer:
        return json.load(answer)


def wait(what: str, look, seconds: float = 90):
    until, last = time.monotonic() + seconds, None
    while time.monotonic() < until:
        try:
            found = look()
            if found:
                return found
        except (OSError, ValueError) as exc:
            last = exc
        time.sleep(0.3)
    raise SystemExit(f"FAILED: {what} did not happen within {seconds:.0f} s ({last})")


PICTURE = """const [port, file] = process.argv.slice(1);
(async () => {
  const pages = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  const page = new WebSocket(pages.find((p) => p.url.includes('embedded=1')).webSocketDebuggerUrl);
  page.onopen = () => page.send(JSON.stringify({ id: 1, method: 'Page.captureScreenshot' }));
  page.onmessage = ({ data }) => {
    const answer = JSON.parse(data);
    if (answer.id !== 1) return;
    require('node:fs').writeFileSync(file, Buffer.from(answer.result.data, 'base64'));
    process.exit(0);
  };
})();"""


class App:
    """The app with a home, a data folder and ports of its own."""

    pictures: Path | None = None

    def __init__(self, base: Path, data: Path, own_folder: bool) -> None:
        self.home, self.data, self.own_folder = base / "home", data, own_folder
        self.home.mkdir(exist_ok=True)
        self.roaming, self.local = self.home / "AppData/Roaming", self.home / "AppData/Local"
        self.server, self.debug, self.log = free_port(), free_port(), base / "app.log"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("CYMATIX_")}
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home), CYMATIX_NO_KEYRING="1", CYMATIX_DESKTOP_SERVER_PORT=str(self.server))
        if WINDOWS:
            # The installer asks Windows for these folders, which looks at USERPROFILE.
            for folder in (self.roaming, self.local):
                folder.mkdir(parents=True, exist_ok=True)
            self.env.update(APPDATA=str(self.roaming), LOCALAPPDATA=str(self.local))
            # Nothing of the app may find a Python. Elsewhere the system's own lies among its commands.
            name = next(name for name in self.env if name.upper() == "PATH")
            places = self.env[name].split(os.pathsep)
            self.env[name] = os.pathsep.join(p for p in places if p and not any((Path(p) / x).exists() for x in ("python.exe", "python3.exe", "py.exe")))
        if not WINDOWS and not MAC:
            self.env.update(XDG_CONFIG_HOME=str(self.home / ".config"), XDG_DATA_HOME=str(self.home / ".local/share"),
                            XDG_CACHE_HOME=str(self.home / ".cache"), APPIMAGE_EXTRACT_AND_RUN="1")
        self.process = None

    def start(self, program: Path, *more: str, **env: str) -> None:
        command = [str(program), f"--remote-debugging-port={self.debug}", *more]
        if self.own_folder:
            command.append(f"--user-data-dir={self.data}")
        if sys.platform.startswith("linux"):
            if not os.environ.get("DISPLAY"):
                raise SystemExit("the app needs a screen: xvfb-run -a python scripts/smoke_desktop.py")
            command += ["--no-sandbox", "--disable-gpu"]
        print("$", *command, flush=True)
        self.process = subprocess.Popen(command, env={**self.env, **env}, cwd=self.home, stdin=subprocess.DEVNULL,
                                        stdout=open(self.log, "ab"), stderr=subprocess.STDOUT, creationflags=NO_WINDOW,
                                        start_new_session=not WINDOWS)

    def dashboard(self) -> str:
        """The title of the dashboard, once the window shows it."""
        def look():
            pages = get(f"http://127.0.0.1:{self.debug}/json/list")
            return [p["title"] for p in pages if p["url"].startswith("http://127.0.0.1:") and "embedded=1" in p["url"] and p["title"]]
        return wait("the dashboard", look)[0]

    def picture(self, name: str) -> None:
        """Of the window, for people. No picture is no failure."""
        if not self.pictures:
            return
        self.pictures.mkdir(parents=True, exist_ok=True)
        file = self.pictures / f"{sys.platform}-{name}.png"
        time.sleep(3)  # until the page has filled itself
        try:
            subprocess.run(["node", "-e", PICTURE, str(self.debug), str(file)], timeout=30, creationflags=NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print("no picture:", exc)
        print("picture:", file if file.is_file() else "none", flush=True)

    def version(self) -> str:
        agent = get(f"http://127.0.0.1:{self.debug}/json/version")["User-Agent"]
        return next(part for part in agent.split() if part.lower().startswith("cymatix")).split("/")[1]

    def health(self):
        try:
            return get(f"http://127.0.0.1:{self.server}/health")
        except (OSError, ValueError):
            return None

    def kill(self) -> None:
        """As when the system ends it: the engine has to notice by itself."""
        if WINDOWS:
            subprocess.run(["taskkill", "/F", "/PID", str(self.process.pid)], capture_output=True, timeout=30, creationflags=NO_WINDOW)
        else:
            # Only the app: around it there can be what unpacked the AppImage, and
            # below it are the parts of the browser and the engine.
            listed = subprocess.run(["ps", "-A", "-o", "pid=,pgid=,args="], capture_output=True, text=True, check=True, timeout=30).stdout
            for pid, group, words in (line.split(None, 2) for line in listed.splitlines() if len(line.split(None, 2)) == 3):
                if int(group) == self.process.pid and f"--remote-debugging-port={self.debug}" in words and "--type=" not in words:
                    os.kill(int(pid), signal.SIGKILL)
        self.process.wait(timeout=30)


def say(app: App) -> None:
    if app.log.exists():
        print("--- the app said", app.log.read_text(encoding="utf-8", errors="replace")[-6000:], sep="\n", flush=True)


# ── only starting ─────────────────────────────────────────────────────


def program_in(folder: Path) -> Path:
    if folder.suffix == ".app":
        return folder / "Contents/MacOS/Cymatix"
    return folder / ("Cymatix.exe" if WINDOWS else "cymatix-desktop")


def only_start(folder: Path) -> None:
    base = Path(tempfile.mkdtemp(prefix="cymatix-app-")).resolve()
    app = App(base, base / "data", own_folder=True)
    try:
        app.start(program_in(folder.resolve()))
        check("ymatix" in app.dashboard(), "the window shows the dashboard")
        health = wait("the server", app.health)
        check(health["engine"]["name"] == "cymatix-rs", "its server is the Rust one")
        check((app.data / "cymatix.toml").is_file(), "it has settings in its data folder")
        app.picture("started")
        app.kill()
        wait("the end of the server", lambda: app.health() is None)
        check(True, "the engine ends when the app is killed")
    except SystemExit:
        say(app)
        raise
    finally:
        if app.process and app.process.poll() is None:
            app.kill()
        time.sleep(3)
        shutil.rmtree(base, ignore_errors=True)


# ── all of it ─────────────────────────────────────────────────────────


NEW_KEYS = """const { privateKey, publicKey } = require('node:crypto').generateKeyPairSync('ed25519');
const raw = (key, type) => key.export({ format: 'der', type }).subarray(-32).toString('hex');
console.log(raw(privateKey, 'pkcs8'), raw(publicKey, 'spki'));"""


def new_keys() -> dict[str, str]:
    """A pair for this run only, in the variables of ``sign-updates.js``."""
    done = subprocess.run(["node", "-e", NEW_KEYS], capture_output=True, text=True, check=True, timeout=60, creationflags=NO_WINDOW)
    return dict(zip(("CYMATIX_RELEASE_SIGNING_KEY", "CYMATIX_RELEASE_KEY"), done.stdout.split(), strict=True))


def package(version: str, feed: str, key: str, out: Path) -> Path:
    """The installer or AppImage of this version, which looks for updates at ``feed``."""
    arch = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}[platform.machine().lower()]
    command = ["npx.cmd" if WINDOWS else "npx", "electron-builder", "--config", "electron-builder.yml", "--win" if WINDOWS else "--linux", f"--{arch}",
               "--publish", "never", f"-c.extraMetadata.version={version}", f"-c.extraMetadata.releaseKey={key}", f"-c.publish.url={feed}", f"-c.directories.output={out}"]
    subprocess.run(command, cwd=DESKTOP, check=True, timeout=900, creationflags=NO_WINDOW)
    return next(p for p in out.iterdir() if p.suffix == (".exe" if WINDOWS else ".AppImage"))


def serve(folder: Path, port: int) -> None:
    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), functools.partial(Handler, directory=str(folder)))
    server.handle_error = lambda *args: None  # the updater hangs up when it has what it needs
    threading.Thread(target=server.serve_forever, daemon=True).start()


def offer(built: Path, site: Path) -> None:
    for file in built.iterdir():
        if file.is_file() and file.suffix in (".exe", ".AppImage", ".yml", ".blockmap") and file.name != "builder-debug.yml":
            shutil.copy2(file, site / file.name)


def whole_run() -> None:
    if os.environ.get("CI") != "true":
        raise SystemExit("smoke_desktop.py runs the real installer: only in CI. There is --only-start")
    base = Path(tempfile.mkdtemp(prefix="cymatix-app-")).resolve()
    site, port = base / "site", free_port()
    site.mkdir()
    keys = new_keys()
    first, second = (package(v, f"http://127.0.0.1:{port}", keys["CYMATIX_RELEASE_KEY"], base / v) for v in ("0.0.1", "0.0.2"))
    serve(site, port)
    offer(first.parent, site)

    if WINDOWS:
        data = base / "home/AppData/Roaming/Cymatix"
        installed = base / "home/AppData/Local/Programs/Cymatix"
    else:
        data = base / "home/.config/Cymatix"
        installed = base / "apps"
    app = App(base, data, own_folder=False)
    chat = None

    def engine(*args: str) -> str:
        folder = installed if WINDOWS else data
        done = subprocess.run([str(folder / "resources/engine" / f"cymatix-rs{EXE}"), *args], cwd=data, env=app.env, capture_output=True, text=True,
                              encoding="utf-8", timeout=300, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        print(f"$ cymatix-rs {' '.join(args)}\n{done.stdout[-3000:]}{done.stderr[-3000:]}", flush=True)
        check(done.returncode == 0, f"cymatix-rs {args[0]} works")
        return done.stdout

    try:
        if WINDOWS:
            subprocess.run([str(first), "/S"], env=app.env, check=True, timeout=300)
            program = installed / "Cymatix.exe"
        else:
            installed.mkdir()
            program = installed / "Cymatix.AppImage"
            shutil.copy2(first, program)
            program.chmod(0o755)
        check(program.is_file(), "the app is installed")
        # Another program of ours, in the folder of the install script.
        other = app.local / "Programs/cymatix-cli/kept.txt" if WINDOWS else app.home / ".local/share/cymatix/bin/kept.txt"
        other.parent.mkdir(parents=True)
        other.write_text("x", encoding="utf-8")

        app.start(program)
        check("ymatix" in app.dashboard(), "the window shows the dashboard")
        check(app.version() == "0.0.1", "it is the first version")
        wait("the server", app.health)

        note = app.home / "note.md"
        note.write_text("# Tides\n\nThe moon raises two tides a day in most harbours.\n", encoding="utf-8")
        engine("ingest", str(note))
        ask = functools.partial(get, f"http://127.0.0.1:{app.server}/context", {"query": "How many tides a day are there?", "ignore_delivered": True})
        check("two tides" in json.dumps(ask()), "it answers from the file")
        app.picture("first-version")
        settings = app.home / ".cursor/mcp.json"
        engine("mcp", "install", "--host", "cursor", "--scope", "user")
        entry = json.loads(settings.read_text(encoding="utf-8"))["mcpServers"]["cymatix-context"]
        check(Path(entry["command"]).is_file() and entry["args"] == ["mcp", "serve"], "a chat is connected to the engine of the app")
        chat = subprocess.Popen([entry["command"], *entry["args"]], env=app.env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)

        app.kill()
        wait("the end of the server", lambda: app.health() is None)
        check(True, "the engine ends when the app is killed")

        offer(second.parent, site)
        app.start(program, CYMATIX_DESKTOP_SAYS_YES="1")
        wait("the refusal", lambda: "no good signature" in app.log.read_text(encoding="utf-8", errors="replace"), 240)
        time.sleep(5)
        check(app.health() is not None and app.version() == "0.0.1", "an update without our signature is refused")
        app.kill()
        wait("the end of the server", lambda: app.health() is None)

        subprocess.run(["node", "scripts/sign-updates.js", str(second.parent)], cwd=DESKTOP, env={**os.environ, **keys}, check=True, timeout=60, creationflags=NO_WINDOW)
        offer(second.parent, site)
        app.start(program, CYMATIX_DESKTOP_SAYS_YES="1")
        if WINDOWS:
            wait("the update", lambda: second_is_installed(installed), 240)
        else:
            files = lambda: [p for p in installed.iterdir() if p.suffix == ".AppImage"]  # noqa: E731
            wait("the update", lambda: any(p.stat().st_size == second.stat().st_size and p.read_bytes() == second.read_bytes() for p in files()), 240)
            program = files()[0]
        check(chat.poll() is None, "the chat goes on with the program it has")
        came_back = True
        if WINDOWS:
            # The installer starts the app through the shell, so with the folders and
            # the port of this account. Whether it did is judged at the end.
            came_back = is_soon(lambda: is_running(installed), 90)
            print("the installer started the app again:", came_back, flush=True)
        else:
            wait("the server of the new version", app.health, 120)
            check("two tides" in json.dumps(ask()), "the store is still there after the update")
        check(json.loads(settings.read_text(encoding="utf-8"))["mcpServers"].keys() == {"cymatix-context"}, "the update did not disconnect the chat")
        stop_all(installed)
        wait("the end of the server", lambda: app.health() is None)

        app.start(program)
        app.dashboard()
        check(app.version() == "0.0.2", "it is the second version")
        wait("the server", app.health)
        check("two tides" in json.dumps(ask()), "it still answers from the file")
        app.picture("after-the-update")
        store = data / "genomes/main/genome.db"
        if WINDOWS:
            app.kill()
            subprocess.run([str(installed / "Uninstall Cymatix.exe"), "/S"], env=app.env, check=True, timeout=300)
            wait("the end of the uninstaller", lambda: not installed.exists(), 120)
        else:
            stop_all(installed)
            wait("the end of the server", lambda: app.health() is None)
            app.start(program, "--remove", CYMATIX_DESKTOP_SAYS_YES="1")
            app.process.wait(timeout=120)
            check(not (data / "resources").exists(), "the copy of the engine is gone")
        chat.wait(timeout=30)
        check(True, "the chat's program is ended")
        check(json.loads(settings.read_text(encoding="utf-8")) == {"mcpServers": {}}, "the chat is disconnected")
        check(not (app.home / ".cymatix").exists(), "~/.cymatix is gone")
        check(store.is_file() and (data / "cymatix.toml").is_file(), "the store and the settings are still there")
        wait("the end of the browser's files", lambda: not any((data / name).exists() for name in ("Cache", "Local Storage", "Cookies", "Preferences")), 20)
        check(other.is_file(), "the command line version was not touched")
        check(came_back, "the app came back after the update by itself")
        print("left in the data folder:", *sorted(p.name for p in data.iterdir()), sep="\n  ", flush=True)
    except SystemExit:
        say(app)
        raise
    finally:
        if chat and chat.poll() is None:
            chat.kill()
        stop_all(installed)
        shutil.rmtree(base, ignore_errors=True)


def is_soon(look, seconds: float) -> bool:
    until = time.monotonic() + seconds
    while not look():
        if time.monotonic() > until:
            return False
        time.sleep(0.5)
    return True


def is_running(installed: Path) -> bool:
    """Whether Windows runs the app of this folder."""
    script = f"@(Get-Process Cymatix -ErrorAction Ignore | Where-Object Path -eq '{installed / 'Cymatix.exe'}').Count"
    done = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW)
    return done.stdout.strip() not in ("", "0")


def second_is_installed(installed: Path) -> bool:
    done = subprocess.run(["powershell", "-NoProfile", "-Command", f"(Get-Item -LiteralPath '{installed / 'Cymatix.exe'}').VersionInfo.ProductVersion"],
                          capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW)
    return done.stdout.strip().startswith("0.0.2")


def stop_all(installed: Path) -> None:
    """Every process of the app; the updater has started it anew."""
    if WINDOWS:
        subprocess.run(["taskkill", "/F", "/IM", "Cymatix.exe"], capture_output=True, timeout=60, creationflags=NO_WINDOW)
    else:
        subprocess.run(["pkill", "-9", "-f", f"{installed}|cymatix-desktop --"], capture_output=True, timeout=60)
    time.sleep(1)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only-start", type=Path, metavar="FOLDER", help="an unpacked app, or a .app of macOS")
    parser.add_argument("--pictures", type=Path, metavar="FOLDER", help="keep pictures of the window there")
    args = parser.parse_args()
    App.pictures = args.pictures and args.pictures.resolve()
    only_start(args.only_start) if args.only_start else whole_run()
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
