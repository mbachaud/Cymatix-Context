"""Run the launcher and compare what its dashboard shows and does with what Python's did.

    python scripts/parity/launcher_check.py record --rust rust/target/debug/cymatix
    python scripts/parity/launcher_check.py check --rust rust/target/debug/cymatix

``record`` runs Python's launcher and keeps its answers. Each launcher gets a project, a home folder and a server of its
own, all alike. The servers are ``cymatix`` for both, so that only the launchers differ. What this version of the dashboard leaves out (docs/specs/2026-12-24-rust-phase-4-
machine-plan.md, decision 5) is taken out of Python's first; ``serve-python`` starts that one.
"""
from __future__ import annotations

import argparse
import functools
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from threading import Thread
from typing import Any, Dict, List, Mapping, Optional, Tuple

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.parity import recorded
from scripts.parity.build_fixture import OUT, REPO
from scripts.parity.client import NO_WINDOW, clean_env, free_port, request
from scripts.parity.stub_server import CODEX_SKILL, codex, server

TOKEN = "parity-token"
READY = "CYMATIX_LAUNCHER_READY "
OLLAMA = {"/api/ps": [200, {"models": [{"name": "gemma4:e2b", "size": 5_000_000_000}]}]}

CONFIG = """
[genome]
path = "genomes/main/genome.db"
[server]
upstream = "http://127.0.0.1:9"
[plugins]
enabled = false
[trace]
enabled = false
[retrieval]
learn_from_questions = true
packet_combinator = ""
[sync]
roots = ["docs"]
interval_s = 3600
[[lanes]]
name = "staging"
port = {lane}
genome_path = "genomes/staging/genome.db"
genome_source = "snapshot:stable"
autostart = false
program = '{program}'
[[lanes]]
name = "eval"
port = {lane2}
genome_path = "genomes/eval/x.db"
role = "bench"
autostart = false
program = '{program}'
"""


# ── the two launchers ─────────────────────────────────────────────────


def serve_python(argv: List[str]) -> int:
    """Python's launcher without the parts this version drops, with ``cymatix`` for its servers."""
    from cymatix_context.launcher import app, collector, genome_registry, update_check

    binary, port, *rest = argv
    real_templates, real_switchboard = app._get_templates, collector.StateCollector._switchboard_panel

    def templates() -> Any:
        env = real_templates()
        env.globals.update(lacks_bench=True, has_support=True)
        return env

    def switchboard(self: Any) -> Dict[str, Any]:
        panel = real_switchboard(self)
        panel["settings"] = [s for s in panel["settings"] if s["label"] != "ribosome_backend"]
        return panel

    app._get_templates = templates
    app.is_headroom_installed = lambda: False
    collector.StateCollector._switchboard_panel = switchboard  # type: ignore[method-assign]
    # It serves the folder of its source; the Rust launcher has none.
    genome_registry._repo_root = Path.cwd
    update_check.installed_version = lambda *_: "0.0.1"
    app.CymatixSupervisor = functools.partial(  # type: ignore[assignment,misc]
        app.CymatixSupervisor, command=[binary, "serve", "--host", "127.0.0.1", "--port", port], cwd=str(Path.cwd()))
    return app.main(["--headless", "--port", "0", "--cymatix-port", port, *rest])


@dataclass
class World:
    """A project, a home folder and one launcher that runs there."""

    engine: str
    binary: Path
    base: Path
    ollama: str
    port: int = field(default_factory=free_port)
    lane: int = field(default_factory=free_port)
    lane2: int = field(default_factory=free_port)
    process: Optional[subprocess.Popen] = None
    url: str = ""
    #: The server that answered last.
    pid: int = 0
    #: From the first change on, the size of what lies beside a store depends on the moment, and so does the state of the
    #: chat program, which is looked at every five seconds.
    is_changing: bool = False

    @property
    def project(self) -> Path:
        return self.base / "project"

    @property
    def home(self) -> Path:
        return self.base / "home"

    def fill(self) -> None:
        for path in ("genomes/main/genome.db", "genomes/other.db", "genomes/a/b/deep.db", "benchmarks/x/main.genome.db"):
            (self.project / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(OUT / ("store.db" if "main/" in path else "store-parties.db"), self.project / path)
            # Which is the newest decides about the order.
            os.utime(self.project / path, (1.7e9 + len(path), 1.7e9 + len(path)))
        (self.project / "genomes/other.db.tagidx").write_bytes(b"x" * 5000)
        (self.project / "genomes/other.db.tantivy.old-12-3").mkdir()
        (self.project / "genomes/other.db.tantivy.old-12-3" / "f").write_bytes(b"x" * 300)
        (self.project / "genomes/junk.db").write_bytes(b"no store at all, but long enough to be read" * 50)
        os.utime(self.project / "genomes/junk.db", (1.6e9, 1.6e9))
        (self.project / "genomes/a/b/c").mkdir()
        shutil.copyfile(OUT / "store-parties.db", self.project / "genomes/a/b/c/too.db")
        os.utime(self.project / "genomes/a/b/c/too.db", (1.5e9, 1.5e9))
        with closing(sqlite3.connect(self.project / "genomes/empty.db")) as conn:
            conn.execute("CREATE TABLE x (y)")
        os.utime(self.project / "genomes/empty.db", (1.4e9, 1.4e9))
        (self.project / "docs").mkdir()
        (self.project / "docs" / "a.md").write_text("# Notes\n\nThe port of the server is 11437.\n", encoding="utf-8")
        (self.project / "cymatix.toml").write_text(CONFIG.format(lane=self.lane, lane2=self.lane2, program=self.binary), encoding="utf-8")
        for path, text in {CODEX_SKILL: "x", "HOME/.codex/config.toml": codex(url=f"http://127.0.0.1:{self.port}")}.items():
            file = Path(path.replace("HOME", str(self.home)))
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text, encoding="utf-8")

    def env(self) -> Dict[str, str]:
        env = clean_env({"HOME": str(self.home), "USERPROFILE": str(self.home), "APPDATA": str(self.home / "appdata"), "CYMATIX_OBSERVABILITY": "0",
                         "CYMATIX_LAUNCHER_TOKEN": TOKEN, "CYMATIX_STATUS_URL": f"http://127.0.0.1:{self.port}", "CYMATIX_COVER_INDEX_AUTOBUILD": "0",
                         "PYTHONUTF8": "1"})
        env["PYTHONPATH"] = str(REPO)
        return env

    def start(self) -> None:
        more = ["--ollama-base-url", self.ollama]
        line = {
            "python": [sys.executable, str(Path(__file__).resolve()), "serve-python", str(self.binary), str(self.port), *more],
            "rust": [str(self.binary), "launcher", "--headless", "--port", "0", "--cymatix-port", str(self.port), *more],
        }[self.engine]
        with (self.base / "stderr.log").open("wb") as log:
            self.process = subprocess.Popen(line, cwd=self.project, env=self.env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                            stderr=log, creationflags=NO_WINDOW)
        assert self.process.stdout is not None
        for raw in self.process.stdout:
            text = raw.decode("utf-8", "replace")
            if text.startswith(READY):
                ready = json.loads(text[len(READY):])
                assert ready["host"] == "127.0.0.1" and ready["pid"] > 0, ready
                self.url = f"http://127.0.0.1:{ready['port']}"
                # Python logs every request there: a full pipe would stop it.
                Thread(target=self.process.stdout.read, daemon=True).start()
                return
        raise RuntimeError(f"{self.engine}: no launcher\n{self.log()}")

    def log(self) -> str:
        """Its end, without the lines about each request."""
        lines = (self.base / "stderr.log").read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(line for line in lines if " httpx INFO" not in line and "Config loaded" not in line)[-3000:]

    def ask(self, method: str, path: str, body: Any = None, headers: Optional[Mapping[str, Optional[str]]] = None) -> Tuple[int, str, Any]:
        """Status, content type and body; ``None`` as a header takes a usual one away."""
        all_: Dict[str, Optional[str]] = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json", **(headers or {})}
        data = body if isinstance(body, bytes) else None if body is None else json.dumps(self.real(body)).encode()
        req = urllib.request.Request(self.url + path, data=data, method=method, headers={k: self.real(v) for k, v in all_.items() if v is not None})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _Stay)
        try:
            with opener.open(req, timeout=30) as resp:
                status, kind, raw = resp.status, resp.headers.get("Content-Type", ""), resp.read()
        except urllib.error.HTTPError as exc:
            with exc:
                status, kind, raw = exc.code, exc.headers.get("Content-Type", ""), exc.read()
        if "json" in kind:
            return status, kind, json.loads(raw)
        return status, kind, raw.decode("utf-8") if kind.startswith("text/") or path.endswith(".js") else raw

    def real(self, value: Any) -> Any:
        """``PROJECT`` and ``OWN`` in a request as this one's own."""
        if isinstance(value, str):
            return value.replace("PROJECT", str(self.project)).replace("OWN", self.url)
        if isinstance(value, dict):
            return {k: self.real(v) for k, v in value.items()}
        return [self.real(v) for v in value] if isinstance(value, list) else value

    def shown(self, text: str) -> str:
        """Without what differs between the two for no reason of theirs."""
        for path, name in ((self.project, "PROJECT"), (self.home, "HOME")):
            for one in (str(path), str(path).replace("\\", "\\\\"), path.as_posix()):
                text = text.replace(one, name)
        for port, name in ((self.port, "PORT"), (self.lane, "LANE"), (self.lane2, "LANE2"), (int(self.url.rsplit(":", 1)[1]), "LAUNCHER")):
            text = re.sub(rf"(?<!\d){port}(?!\d)", name, text)
        return text

    def until_it_runs(self, store: str) -> None:
        """Until another server than before answers, with this store."""
        until = time.monotonic() + 20
        while time.monotonic() < until:
            state = self.ask("GET", "/api/state")[2]
            live = (state["database"].get("live") or {}).get("path") or ""
            pid = state["cymatix"].get("pid")
            if live.replace("\\", "/").endswith(store) and pid not in (None, self.pid) and not state["cymatix"].get("start_pending"):
                self.pid = pid
                return
            time.sleep(0.2)
        raise RuntimeError(f"{store} is not served\n{self.log()}")

    def stop(self) -> None:
        """If something went wrong; else the last request has ended everything."""
        if self.process is not None and self.process.poll() is None:
            try:
                self.ask("POST", "/api/shutdown")
                self.process.wait(timeout=20)
            except Exception as exc:  # noqa: BLE001 - it is ended either way
                print(f"{self.engine}: {exc!r}", file=sys.stderr)
                self.process.kill()


class _Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


# ── what is asked ─────────────────────────────────────────────────────

STORE, OTHER = "PROJECT/genomes/main/genome.db", "PROJECT/genomes/other.db"


def seed(world: World) -> None:
    """Gives the server something to tell."""
    url = f"http://127.0.0.1:{world.port}"
    for handle, host in (("me", "codex"), ("you", "vscode"), ("me", "codex")):
        request(f"{url}/sessions/register", {"party_id": "local", "handle": handle, "mcp_host": host, "agent_kind": "codex", "model_id": "m-1"})
    for query in ("what is the cache eviction policy?", "Which port does the server use?", "zzyzx"):
        for path in ("/context", "/context/packet"):
            request(url + path, {"query": query, "ignore_delivered": True})


Step = Tuple[str, str, Any, Optional[Dict[str, Optional[str]]]]


def get(path: str, headers: Optional[Dict[str, Optional[str]]] = None) -> Step:
    return ("GET", path, None, headers)


def post(path: str, body: Any = None, headers: Optional[Dict[str, Optional[str]]] = None) -> Step:
    return ("POST", path, body, headers)


NOBODY: Dict[str, Optional[str]] = {"Authorization": None}
PAGES = [get(path) for path in ("/", "/?embedded=1", "/api/state/panels", "/api/state", "/api/lanes", "/api/genomes", "/api/plugins")]

READ: List[Step] = [
    *PAGES,
    get("/api/state/panels", {"Sec-Fetch-Mode": "navigate"}),
    *[get(f"/static/{name}") for name in ("launcher.css", "launcher.js", "plugins.js", "support.js", "icons/favicon.ico", "nothing.js", "../app.py", "%2e%2e/app.py")],
    get("/nothing"), get("/api/control/start"), post("/api/state"),
    # Who may ask.
    *[get(path, NOBODY) for path in ("/", "/api/state", "/static/launcher.js", "/api/plugins", "/nothing")],
    get("/api/lanes", {"Authorization": "Bearer wrong"}), get("/api/lanes", {"Authorization": f"bearer {TOKEN}"}),
    get("/api/lanes", {**NOBODY, "Cookie": f"a=b; cymatix_launcher_token={TOKEN}"}), get("/api/lanes", {**NOBODY, "Cookie": "cymatix_launcher_token=x"}),
    post("/api/control/restart", None, NOBODY), *[get(path, {"Host": "evil.example"}) for path in ("/", "/api/state", "/api/plugins")], post("/api/plugins/x/actions/y"),
    post("/api/plugins/x/actions/y", None, {"X-Cymatix-Action": "1"}),
    # Not what is about the account: Python looks into the keyring of this computer.
    get("/api/plugin-manager/state", NOBODY), get("/api/plugin-manager/state", {"Host": "evil.example"}),
    post("/api/plugin-manager/account/signin/start"), post("/api/plugin-manager/plugins/x/enable"),
    *[post(f"/api/plugin-manager/plugins/x/{action}", None, {"X-Cymatix-Action": "1"}) for action in ("enable", "disable", "uninstall", "dance")],
    post("/api/control/restart", None, {"Origin": "http://evil.example"}),
    # What makes no sense.
    post("/api/control/lanes/none/start"), post("/api/control/lanes/staging/dance"), post("/api/control/lanes/stable/snapshot"),
    post("/api/control/lanes/eval/snapshot"), post("/api/control/lanes/eval/stop"), post("/api/control/start"),
    *[post(path, body) for path in ("/api/genome/settings", "/api/genome/select", "/api/genome/create") for body in ({}, {"path": ""})],
    post("/api/genome/settings", {"path": "PROJECT/nothing.db", "frozen": True}), post("/api/genome/settings", {"path": OTHER}),
    *[post("/api/genome/settings", {"path": OTHER, **change}) for change in (
        {"frozen": 1}, {"sync_enabled": "yes"}, {"sync_enabled": None}, {"sync_roots": "x"}, {"sync_roots": [1]}, {"sync_roots": ["PROJECT/none"]},
        {"sync_interval_s": True}, {"sync_interval_s": "5"}, {"sync_include": "x"}, {"sync_include": [1]}, {"sync_exclude": 5}, {"sync_max_file_bytes": 1.5},
        {"sync_max_file_bytes": True})],
    post("/api/genome/select", {"path": "PROJECT/nothing.db"}), post("/api/genome/create", {"path": "PROJECT/x.txt"}), post("/api/genome/create", {"path": OTHER}),
]

#: Each changes something; a text is the store that has to be served before the next one.
WRITE: List[Any] = [
    post("/api/sync/rescan"),
    *[post("/api/genome/settings", {"path": OTHER, **change}) for change in (
        {"frozen": True}, {"frozen": False, "sync_enabled": True, "sync_roots": ["PROJECT/docs", "PROJECT/docs/../docs", "PROJECT/genomes"]},
        {"sync_interval_s": 1}, {"sync_include": ["MD", " .txt", ".md", "", "."], "sync_exclude": [" a ", "a", ""], "sync_max_file_bytes": 5},
        {"sync_include": None, "sync_max_file_bytes": 10**12}, {"sync_enabled": False})],
    *PAGES[2:6],
    post("/api/genome/settings", {"path": STORE, "sync_enabled": True, "sync_roots": ["PROJECT/docs"]}), "main/genome.db",
    post("/api/sync/rescan"), get("/api/state"),
    post("/api/genome/select", {"path": OTHER}), "other.db", *PAGES[2:6],
    post("/api/genome/create", {"path": "PROJECT/genomes/new/one.db"}), "new/one.db", *PAGES[2:6],
    post("/api/control/lanes/staging/start"), post("/api/control/lanes/staging/start"), post("/api/control/lanes/staging/snapshot"),
    get("/api/lanes"), post("/api/control/lanes/staging/restart"), post("/api/control/lanes/staging/stop"), post("/api/control/lanes/staging/stop"),
    post("/api/control/lanes/eval/start"),
    post("/api/control/restart"), post("/api/control/stop"), post("/api/control/stop"), post("/api/sync/rescan"), *PAGES[:6], post("/api/control/start"),
    post("/api/control/lanes/stable/restart"), post("/api/shutdown"),
]

# ── comparing ─────────────────────────────────────────────────────────

#: Numbers that depend on the moment or on the computer; only their kind is compared.
PASSING = {"pid", "uptime_s", "last_restart_at", "at", "last_seen_s_ago", "last_activity_s_ago", "ts", "total_ms", "mtime", "age_s", "fresh_for_s", "observed_at",
           "last_success_at", "last_attempt_at", "seconds", "taken_at", "used_bytes", "free_bytes", "used_human", "free_human", "used_pct", "request_id",
           "participant_id", "participant_id_short", "checked_at", "harmonic_links", "duration_s", "last_pass_at", "last_pass", "started_at", "finished_at", "elapsed_s", "refresh_state"}
#: Left out in this version, or about the version itself.
DROPPED = {"observability", "bench"}
#: Before ports are named: the number of a process can be that of a port.
PIDS = ((r"pid=\d+", "pid=N"), (r"pid \d+", "pid N"), (r"PID \d+", "PID N"), (r"(?<=<dt>PID</dt>\n      <dd>)\d+", "N"))
PASSING_HTML = (
    (r"\d{4}-\d\d-\d\dT[\d:.]+Z", "TIME"), (r"[\d.]+s ago", "AGO"), (r"[\d.]+ ms", "MS"), (r"(?<=last / )[\d.]+ avg / [\d.]+ p95", "MS"),
    (r'data-(fresh-for|age)-s="[\d.]+"', "AGE"), (r"[\d.]+ [KMGT]?B used · [\d.]+ [KMGT]?B free", "SPACE"),
    (r"(?<=SPACE of )[\d.]+ [KMGT]?B", "SPACE"), (r'aria-valuenow="[\d.]+"', "SPACE"), (r'style="width: [\d.]+%"', "SPACE"), (r"<code>[0-9a-f-]{8,}</code>", "ID"),
    (r"(agent-id\">|full id )[0-9a-f-]+", "ID"),
    # Questions add some, and the count is kept for 30 seconds.
    (r"\d+</strong> harmonic links", "N harmonic links"), (r'data-refresh-state="\w+"', ""), (r"<dt>Refresh</dt><dd>\w+</dd>", ""),
)


def without_pids(text: str) -> str:
    for pattern, name in PIDS:
        text = re.sub(pattern, name, text)
    return text


def plain(value: Any, world: World, name: str = "") -> Any:
    if value is not None and (name in PASSING or world.is_changing and name.startswith(("sidecar_", "total_disk_"))):
        return "number" if isinstance(value, (int, float)) and not isinstance(value, bool) else type(value).__name__
    if isinstance(value, dict):
        if name == "volume":  # the disk of this computer
            return {k: "number" if isinstance(v, (int, float)) else type(v).__name__ for k, v in value.items()}
        if name in ("stages", "latency_ms") or name == "host_status" and world.is_changing:
            return sorted(value)
        return {k: plain(v, world, k) for k, v in value.items() if k not in DROPPED}
    if isinstance(value, list):
        return [plain(v, world) for v in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, int) and value in (world.port, world.lane, world.lane2):
        return world.shown(str(value))
    return world.shown(without_pids(value)) if isinstance(value, str) else value


def plain_html(text: str, world: World) -> str:
    text = world.shown(without_pids(text))
    sizes = ((r"(?<=Sidecars/WAL: )[^\"]+", "SIZE"), (r"(?<= documents · )[\d.]+ \w+", "SIZE"),
             (r"(?s)(?<=panel--host-status\").*?(?=</section>)", "HOST")) if world.is_changing else ()
    for pattern, name in (*PASSING_HTML, *sizes):
        text = re.sub(pattern, name, text)
    return text


def differences(at: str, python: Any, rust: Any) -> List[str]:
    if isinstance(python, dict) and isinstance(rust, dict):
        return [line for key in sorted({*python, *rust})
                for line in differences(f"{at}.{key}", python.get(key, "(missing)"), rust.get(key, "(missing)"))]
    if isinstance(python, list) and isinstance(rust, list) and len(python) == len(rust):
        return [line for i, (a, b) in enumerate(zip(python, rust)) for line in differences(f"{at}[{i}]", a, b)]
    if isinstance(python, str) and isinstance(rust, str) and "\n" in python and python != rust:
        lines = list(zip(python.split("\n"), rust.split("\n")))
        first = next((i for i, (a, b) in enumerate(lines) if a != b), len(lines))
        return [f"{at} line {first}:\n    Python {python.split(chr(10))[first:first + 2]}\n    Rust   {rust.split(chr(10))[first:first + 2]}"]
    return [] if python == rust else [f"{at}: Python {python!r:.300}, Rust {rust!r:.300}"]


def run(world: World) -> List[Tuple[str, Any]]:
    out: List[Tuple[str, Any]] = []

    def one(step: Step) -> None:
        method, path, body, headers = step
        began = time.monotonic()
        try:
            status, kind, answer = world.ask(*step)
        except OSError as exc:
            raise RuntimeError(f"{step}: {exc!r}\n{world.log()}") from exc
        if (took := time.monotonic() - began) > 5:
            print(f"{world.engine}: {method} {path} took {took:.0f} s", file=sys.stderr)
        shown = plain_html(answer, world) if kind.startswith("text/html") else plain(answer, world)
        name = f"{method} {path} {json.dumps(body) if body is not None else ''} {json.dumps(headers) if headers else ''}".rstrip()
        # Python asks the system for the type of a script and of an icon.
        kind = "a file" if path.endswith((".js", ".ico")) and status == 200 else kind
        if path.startswith("/static/") and isinstance(shown, str):
            shown = shown.replace("\r\n", "\n")  # as git checked the file out
        out.append((name, {"status": status, "type": kind, "body": shown}))

    world.fill()
    world.start()
    try:
        world.until_it_runs("main/genome.db")
        seed(world)
        # The first pages came before the seed; what they were given is kept for five seconds.
        time.sleep(5.1)
        world.ask("GET", "/api/state")
        time.sleep(0.5)
        for step in READ:
            one(step)
        world.is_changing = True
        for step in WRITE:
            world.until_it_runs(step) if isinstance(step, str) else one(step)
        assert world.process is not None
        out.append(("exit code", world.process.wait(timeout=20)))
    except Exception as exc:  # noqa: BLE001 - what was answered until then is compared
        out.append((f"failed: {exc!r}", f"{world.engine}: {exc}"))
        return out
    finally:
        world.stop()
    for path in sorted([*world.project.rglob("*.cymatix.json"), world.home / ".cymatix/launcher/selected_genome.json"]):
        out.append((world.shown(str(path)), plain(json.loads(path.read_text(encoding="utf-8")), world)))
    return out


def _run_one(engine: str, binary: Path) -> List[List[Any]]:
    base = Path(tempfile.mkdtemp(prefix="cymatix-launchers-")).resolve()
    try:
        with server(OLLAMA) as ollama:
            world = World(engine, binary.resolve(), base / engine, ollama)
            world.project.mkdir(parents=True)
            world.home.mkdir()
            return recorded.plain(run(world))
    finally:
        end_servers(binary.resolve(), base)
        shutil.rmtree(base, ignore_errors=True)


def record(binary: Path) -> int:
    kept = _run_one("python", binary)
    if failed := [problem for name, problem in kept if name.startswith("failed: ")]:
        raise RuntimeError(f"nothing recorded: {failed}")
    recorded.save_json(f"launcher-{recorded.SYSTEM}", kept)
    return 0


def check(binary: Path) -> int:
    python, rust = recorded.load_json(f"launcher-{recorded.SYSTEM}"), _run_one("rust", binary)
    wrong = [line for (name, a), (_, b) in zip(python, rust) for line in differences(name, a, b)]
    if [name for name, _ in python] != [name for name, _ in rust]:
        wrong.append("they did not write the same files")
    wrong += [problem for name, problem in rust if name.startswith("failed: ")]
    print("\n".join(wrong))
    print(f"{len(python)} answers and files compared, {len(wrong)} differences")
    return 1 if wrong else 0


def end_servers(binary: Path, base: Path) -> None:
    """Those that a launcher left behind: this program, in a folder below ``base``."""
    import psutil

    for process in psutil.process_iter(["exe"]):
        try:
            if process.info["exe"] and Path(process.info["exe"]) == binary and Path(process.cwd()).is_relative_to(base):
                print(f"left behind: {process.cmdline()}", file=sys.stderr)
                process.kill()
        except psutil.Error:
            continue


def main(argv: Optional[List[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["serve-python"]:
        return serve_python(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("record", "check"))
    parser.add_argument("--rust", type=Path, required=True)
    args = parser.parse_args(argv)
    return record(args.rust) if args.command == "record" else check(args.rust)


if __name__ == "__main__":
    sys.exit(main())
