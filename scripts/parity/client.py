"""Start an engine on a copy of a store and ask it questions over HTTP."""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

REPO = Path(__file__).resolve().parents[2]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Never through a proxy: these are loopback servers.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def shipped_settings(learns: bool = True) -> str:
    """``cymatix.toml``, with a store that learns from questions as Python's always
    does. The Rust version does so only when told to, and Python does not know the key."""
    text = (REPO / "cymatix.toml").read_text(encoding="utf-8")
    text, changed = re.subn(r"(?m)^\[retrieval\]$", f"[retrieval]\nlearn_from_questions = {str(learns).lower()}", text)
    if changed != 1:
        raise RuntimeError("cymatix.toml has no [retrieval] section")
    return text


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def request(url: str, body: Optional[dict] = None, timeout: float = 60.0,
            method: Optional[str] = None) -> Dict[str, Any]:
    """``{"status": int, "body": parsed JSON or text}``; HTTP errors are answers too.

    Without ``method`` it is a POST if there is a body, else a GET."""
    req = urllib.request.Request(
        url, data=None if body is None else json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method=method)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        with exc:
            status, raw = exc.code, exc.read()
    text = raw.decode("utf-8")
    try:
        return {"status": status, "body": json.loads(text)}
    except ValueError:
        return {"status": status, "body": text}


def python_answers(settings: str) -> str:
    """These settings, with packets ranked as Python ranked them and no matching parts. Both defaults of the Rust version differ since 2026-12-27."""
    for section, line in (("retrieval", 'packet_combinator = ""'), ("budget", "matching_parts = false")):
        settings, changed = re.subn(rf"(?m)^\[{section}\][ \t]*$", f"[{section}]\n{line}", settings, count=1)
        if changed != 1:
            raise RuntimeError(f"no [{section}] in the settings")
    return settings


def ask(url: str, query: Mapping[str, Any], timeout: float = 60.0) -> Dict[str, Any]:
    """One question from ``queries.jsonl``: ``{"id", "status", "body"}``."""
    return {"id": query["id"], **request(url + query["endpoint"], query["body"], timeout)}


@dataclass
class Server:
    url: str
    process: subprocess.Popen
    log: Path

    def stop(self) -> None:
        self.process.terminate()
        try:
            self.process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=20)

    def __enter__(self) -> "Server":
        return self

    def __exit__(self, *exc: object) -> None:
        code = self.process.poll()
        if code is not None and exc[0] is not None:
            words = self.log.read_text(encoding="utf-8", errors="replace")[-3000:]
            print(f"{self.url} had ended with exit code {code}. Its last words:\n{words}", file=sys.stderr, flush=True)
        self.stop()


def clean_env(extra: Mapping[str, str]) -> Dict[str, str]:
    """This process's environment without its Cymatix settings, plus ``extra``."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("CYMATIX_")}
    env.update(extra)
    return env


def wait_ready(server: Server, timeout: float = 900.0) -> Server:
    """Wait for ``/health``, whose first answer takes minutes on a cold 13 GB store."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if server.process.poll() is not None:
            break
        try:
            left = max(1.0, deadline - time.monotonic())
            if request(server.url + "/health", timeout=left)["status"] == 200:
                return server
        except OSError:
            pass
        time.sleep(0.1)
    server.stop()
    raise RuntimeError(f"engine did not start; log: {server.log}\n" + server.log.read_text(
        encoding="utf-8", errors="replace")[-3000:])


def start_python_server(store: Path, config: Path, env: Mapping[str, str],
                        port: Optional[int] = None, log: Optional[Path] = None) -> Server:
    """The Python engine from this checkout. It writes to ``store``: pass a copy."""
    port = port or free_port()
    if log is None:
        log = Path(tempfile.gettempdir()) / f"cymatix-parity-{port}.log"
    full = clean_env({**env, "CYMATIX_GENOME_PATH": str(store), "CYMATIX_CONFIG": str(config)})
    full["PYTHONPATH"] = os.pathsep.join(p for p in (str(REPO), full.get("PYTHONPATH", "")) if p)
    return _start([sys.executable, "-m", "uvicorn", "cymatix_context._asgi:app", "--host", "127.0.0.1",
                   "--port", str(port), "--log-level", "warning"], full, port, log)


def start_rust_server(binary: Path, store: Path, config: Path, env: Mapping[str, str],
                      port: Optional[int] = None, log: Optional[Path] = None, read_only: bool = True) -> Server:
    """``cymatix serve``. With ``read_only=False`` it writes to ``store``: pass a copy."""
    port = port or free_port()
    if log is None:
        log = Path(tempfile.gettempdir()) / f"cymatix-parity-{port}.log"
    command = [str(binary), "serve", "--config", str(config), "--store", str(store), "--port", str(port),
               *(["--read-only"] if read_only else [])]
    return _start(command, clean_env(env), port, log)


def _start(command: List[str], env: Mapping[str, str], port: int, log: Path) -> Server:
    with open(log, "wb") as fh:
        process = subprocess.Popen(command, cwd=REPO, env=dict(env), stdin=subprocess.DEVNULL, stdout=fh,
                                   stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
    return wait_ready(Server(f"http://127.0.0.1:{port}", process, log))
