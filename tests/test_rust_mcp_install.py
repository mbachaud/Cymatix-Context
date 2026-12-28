"""``cymatix-rs mcp install`` and ``remove`` leave the same files as ``cymatix mcp``, for every chat program.

Both get a home folder, a project and an ``APPDATA`` of their own.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

import pytest

from scripts.parity import tape
from scripts.parity.client import NO_WINDOW, clean_env
from tests.test_rust_ingest_command import BINARY

needs_rust = pytest.mark.skipif(BINARY is None, reason="no cymatix-rs program")
#: Given to both, so that their files are equal to the byte.
PROGRAM = ["--server-command", "cymatix-engine", "--server-arg", "mcp", "--server-arg=--stdio"]

#: Which chat programs there are and where each keeps its settings: the table the program is built with.
KNOWN = json.loads((Path(__file__).resolve().parents[1] / "rust/cymatix/src/chats/hosts.json").read_text(encoding="utf-8"))
HOSTS = KNOWN["hosts"]
PLACES = [(host, scope) for host, about in HOSTS.items() for scope in (about["config"] or ["user"])]
SKILLS = [(host, scope) for host, about in HOSTS.items() for scope in about["skill"]]
#: The one path that depends on the system.
DESKTOP = KNOWN["claude_desktop"][sys.platform if sys.platform in ("win32", "darwin") else "linux"]


@dataclass
class Machine:
    root: Path

    @property
    def home(self) -> Path:
        return self.root / "home"

    @property
    def project(self) -> Path:
        return self.root / "project"

    def config(self, host: str, scope: str) -> Path:
        if host == "claude-desktop":
            return self.root / "appdata" / DESKTOP.removeprefix("AppData/Roaming/") if sys.platform == "win32" else self.home / DESKTOP
        return self.place(scope) / HOSTS[host]["config"][scope]

    def place(self, scope: str) -> Path:
        return self.home if scope == "user" else self.project

    def shown(self, text: str) -> str:
        """Output without what is of this machine or this moment."""
        text = text.replace(str(self.root), "ROOT").replace(json.dumps(str(self.root))[1:-1], "ROOT")
        # Alike on all systems, for the recording.
        text = re.sub(r"ROOT[\\\w.\-/ ]*", lambda m: m[0].replace("\\\\", "/").replace("\\", "/"), text)
        return re.sub(r"\.bak-\d{8}-\d{6}-\d{6}", ".bak-TIME", text)

    def files(self) -> dict:
        return {self.shown(p.relative_to(self.root).as_posix()): self.shown(p.read_bytes().decode("utf-8", "replace"))
                for p in sorted(self.root.rglob("*")) if p.is_file() and p.name != "cymatix.toml"}


class Python(Machine):
    """What Python did when this was recorded."""

    def run(self, *args: str):
        return tuple(tape.answer(["run", *args], lambda: self._run(*args)))

    def files(self) -> dict:
        return tape.answer("files", super().files)

    def _run(self, *args: str):
        from cymatix_context.cli import cmd_mcp
        out, err = io.StringIO(), io.StringIO()
        before = os.environ.copy()
        os.environ.update(APPDATA=str(self.root / "appdata"), CYMATIX_CONFIG=str(self.root / "cymatix.toml"))
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cmd_mcp.run([*args, "--home", str(self.home), "--workspace", str(self.project)])
        except SystemExit as exc:
            code = exc.code
        finally:
            os.environ.clear()
            os.environ.update(before)
        return code, self.shown(out.getvalue()), self.shown(err.getvalue())


class Rust(Machine):
    def run(self, *args: str, where: bool = True):
        env = clean_env({"APPDATA": str(self.root / "appdata"), "CYMATIX_CONFIG": str(self.root / "cymatix.toml"),
                         "HOME": str(self.home), "USERPROFILE": str(self.home)})
        place = ["--home", str(self.home), "--workspace", str(self.project)] if where else []
        done = subprocess.run([str(BINARY), "mcp", *args, *place], capture_output=True, text=True, encoding="utf-8", timeout=30,
                              env=env, cwd=self.project, creationflags=NO_WINDOW)
        return done.returncode, self.shown(done.stdout), self.shown(done.stderr)


@pytest.fixture
def machines(tmp_path):
    out = []
    for kind in (Python, Rust):
        machine = kind(tmp_path / kind.__name__.lower())
        for folder in (machine.home, machine.project, machine.root / "appdata"):
            folder.mkdir(parents=True)
        (machine.root / "cymatix.toml").write_text('[[lanes]]\nname = "staging"\nport = 11999\ngenome_path = "s/genome.db"\n', encoding="utf-8")
        out.append(machine)
    return out


def write(machines, host, scope, text):
    for machine in machines:
        path = machine.config(host, scope)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode())


def nested(host, servers) -> dict:
    for key in reversed(HOSTS[host]["container"]):
        servers = {key: servers}
    return servers


def is_toml(host) -> bool:
    return HOSTS[host]["format"] == "toml"


def toml(data: dict, at: tuple = ()) -> str:
    """Enough of TOML for the settings here."""
    def value(v) -> str:
        if isinstance(v, dict):
            return "{" + ", ".join(f"{json.dumps(k)} = {value(x)}" for k, x in v.items()) + "}"
        if isinstance(v, list):
            return "[" + ", ".join(map(value, v)) + "]"
        return json.dumps(v, ensure_ascii=False)
    tables = {k: v for k, v in data.items() if isinstance(v, dict)}
    lines = [f"[{'.'.join(map(json.dumps, at))}]"] if at else []
    lines += [f"{json.dumps(k)} = {value(v)}" for k, v in data.items() if k not in tables]
    return "\n".join(lines) + "\n" + "".join("\n" + toml(v, (*at, k)) for k, v in tables.items())


def same(machines, *args, only_code=False):
    (code, out, err), rust = (machine.run(*args) for machine in machines)
    if only_code:
        assert rust[0] == code, rust[2]
        assert bool(rust[2]) == bool(err)
    else:
        assert rust == (code, out, err)
    return code, out


def same_files(machines):
    python, rust = (machine.files() for machine in machines)
    for name in python:
        # Python writes TOML anew; Rust edits it, so only what it says is equal.
        if ".toml" in name and python[name] != rust.get(name):
            assert tomllib.loads(rust[name]) == tomllib.loads(python[name])
            rust[name] = python[name]
    assert rust == python


@needs_rust
@pytest.mark.parametrize("host, scope", PLACES)
def test_install_and_remove(machines, host, scope):
    at = ["--host", host, "--scope", scope]
    assert same(machines, "install", *at, *PROGRAM, "--dry-run")[0] == 0
    same_files(machines)
    # Into nothing, then once more, then a second lane.
    for args in ([*at], [*at], [*at, "--lane", "staging"]):
        assert same(machines, "install", *args, *PROGRAM)[0] == 0
        same_files(machines)
    assert same(machines, "remove", *at, "--dry-run")[0] == 0
    assert same(machines, "remove", *at, "--lane", "staging")[0] == 0
    same_files(machines)
    assert same(machines, "remove", *at)[0] == 0
    assert same(machines, "remove", *at)[1].startswith("no Cymatix entries found")
    same_files(machines)


OTHERS = {
    "numbers": {"a": 1.5, "b": 100000, "c": -0.0, "d": True, "e": [1, "two", {"x": []}]},
    "text": "Stra\u00dfe \u2192 \U0001f600 \"quoted\" \\ back\n",
}


@needs_rust
@pytest.mark.parametrize("host, scope", PLACES)
@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_the_rest_of_a_file_stays(machines, host, scope, ending):
    ours = {"command": "wrapper", "args": ["--mine"], "note": "kept", "env": {"CYMATIX_USER": "me", "CYMATIX_AGENT_KIND": "own"}}
    data = {**OTHERS, **nested(host, {"other": {"command": "x"}, "cymatix-context": ours})}
    text = toml(data) if is_toml(host) else json.dumps(data, indent=4, ensure_ascii=False)
    write(machines, host, scope, text.replace("\n", ending))
    at = ["--host", host, "--scope", scope]
    assert same(machines, "install", *at)[0] == 0  # keeps the command that is there
    same_files(machines)
    assert same(machines, "install", *at, *PROGRAM)[0] == 0
    same_files(machines)
    assert same(machines, "remove", *at)[0] == 0
    same_files(machines)


@needs_rust
@pytest.mark.parametrize("host, scope", PLACES)
def test_a_file_that_makes_no_sense_is_left_alone(machines, host, scope):
    at = ["--host", host, "--scope", scope]
    broken = [b"{ not json [", b"\xff\xfe", b"\xef\xbb\xbf{}", b"[1, 2]"]
    shaped = [nested(host, 3), nested(host, ["x"])]
    broken += [(toml(data) if is_toml(host) else json.dumps(data)).encode() for data in shaped]
    for text in broken:
        write(machines, host, scope, text)
        before = [machine.files() for machine in machines]
        assert same(machines, "install", *at, *PROGRAM, only_code=True)[0] == 1
        same(machines, "remove", *at, only_code=True)
        assert [machine.files() for machine in machines] == before


@needs_rust
@pytest.mark.parametrize("host, scope", SKILLS)
def test_skills(machines, host, scope):
    at = ["--host", host, "--scope", scope]
    for args in ([*at, "--dry-run"], at, at):
        assert same(machines, "install-skill", *args)[0] == 0
        same_files(machines)
    for machine in machines:
        skill = machine.place(scope) / HOSTS[host]["skill"][scope]
        skill.parent.mkdir(parents=True, exist_ok=True)
        skill.write_text("mine\n", encoding="utf-8")
    assert same(machines, "install-skill", *at)[0] == 0
    same_files(machines)
    if scope in (HOSTS[host]["config"] or ["user"]):
        for args in ([*at, "--dry-run"], at):
            assert same(machines, "install", *args, *PROGRAM, "--with-skill")[0] == 0
            same_files(machines)
    same(machines, "remove", *at)


@needs_rust
@pytest.mark.parametrize("scope", ["workspace", "user"])
def test_plugin(machines, scope):
    at = ["--host", "antigravity", "--scope", scope]
    for args in ([*at, "--dry-run"], at, [*at, "--lane", "staging"]):
        assert same(machines, "install-plugin", *args, *PROGRAM)[0] == 0
        same_files(machines)
    assert same(machines, "remove", "--all")[0] == 0
    same_files(machines)


@needs_rust
def test_what_does_not_fit(machines):
    for args in (["install", "--host", "cursor", "--lane", "nope"], ["install-plugin", "--host", "antigravity", "--lane", "nope"],
                 ["install", "--host", "vscode", "--scope", "user"], ["install", "--host", "kimi-code", "--with-skill"],
                 ["install", "--host", "vscode", "--with-skill"]):
        assert same(machines, *args)[0] == 2
        assert all(not machine.files() for machine in machines)
    for args in (["install"], ["install", "--host", "nope"], ["install-skill", "--host", "vscode"], ["install-plugin", "--host", "cursor"],
                 ["remove"], ["remove", "--all", "--host", "cursor"]):
        assert same(machines, *args, only_code=True)[0] == 2


@needs_rust
def test_every_entry_is_found_and_strangers_stay(machines):
    """One that only has our name does not start Cymatix."""
    for host, scope in PLACES:
        entries = {"cymatix-context": {"command": "python", "args": ["-m", "cymatix_context.mcp_server"]}, "cymatix-context-x": {"command": "cymatix-rs"},
                   "cymatix-context-y": {"url": "http://localhost:11441/mcp"}, "cymatix-context-z": {"command": "docker"}, "cymatix": {"command": "python"}}
        data = nested(host, entries)
        write(machines, host, scope, toml(data) if is_toml(host) else json.dumps(data))
    code, out = same(machines, "remove", "--all")
    assert code == 0 and out.count("kept cymatix-context-z") == len({m for m in map(lambda p: machines[0].config(*p), PLACES)})
    same_files(machines)


@needs_rust
def test_lanes(machines):
    def lanes():
        from cymatix_context.cli import cmd_mcp
        out = io.StringIO()
        with pytest.MonkeyPatch.context() as patch, contextlib.redirect_stdout(out):
            patch.setenv("CYMATIX_CONFIG", str(machines[0].root / "cymatix.toml"))
            patch.delenv("CYMATIX_GENOME_PATH", raising=False)
            assert cmd_mcp.run(["lanes"]) == 0
        return out.getvalue()
    code, shown, _ = machines[1].run("lanes", where=False)
    assert (code, shown) == (0, tape.answer("lanes", lanes))


CODEX = """# my settings
model = "x"  # the good one

# about this server
[mcp_servers.cymatix-context]
command = "python"
args = ["-m", "cymatix_context.mcp_server"] # by hand

[mcp_servers.cymatix-context.env]
CYMATIX_USER = 'me'
# after it

[mcp_servers.other]
command = "x"
"""


@needs_rust
def test_rust_keeps_the_comments_of_toml_and_says_what_it_replaces(machines):
    rust = machines[1]
    write([rust], "codex", "user", CODEX)
    code, out, _ = rust.run("install", "--host", "codex")
    path = rust.config("codex", "user")
    text = path.read_text(encoding="utf-8")
    assert code == 0 and "it started the Python version before" in out
    for kept in ("# my settings", "# the good one", "# about this server", "CYMATIX_USER = 'me'", "# after it", "[mcp_servers.other]"):
        assert kept in text
    entry = tomllib.loads(text)["mcp_servers"]["cymatix-context"]
    assert os.path.samefile(entry["command"], BINARY) and entry["args"] == ["mcp", "serve"]
    assert entry["env"]["CYMATIX_USER"] == "me" and entry["env"]["CYMATIX_MCP_URL"] == "http://127.0.0.1:11437"
    assert "Python version" not in rust.run("install", "--host", "codex")[1]
    assert path.read_text(encoding="utf-8") == text

    assert rust.run("remove", "--host", "codex")[0] == 0
    left = path.read_text(encoding="utf-8")
    assert "cymatix" not in left.lower() and "# about this server" in left and "# after it" in left


@needs_rust
def test_an_entry_of_rust_starts_this_program(machines):
    rust = machines[1]
    assert rust.run("install", "--host", "cursor")[0] == 0
    entry = json.loads(rust.config("cursor", "workspace").read_text(encoding="utf-8"))["mcpServers"]["cymatix-context"]
    assert os.path.isabs(entry["command"]) and os.path.samefile(entry["command"], BINARY)
    assert entry["args"] == ["mcp", "serve"]


@needs_rust
def test_numbers_of_any_size_stay(machines):
    """Rust has none longer than 64 bits, and must not round one."""
    long = "123456789012345678901234567890"
    write(machines, "cursor", "workspace", f'{{"id": {long}, "all": [-{long}, 1], "text": "{long}"}}')
    for command in (["install", "--host", "cursor", *PROGRAM], ["remove", "--host", "cursor"]):
        assert same(machines, *command)[0] == 0
        same_files(machines)
    assert f"-{long}" in machines[1].config("cursor", "workspace").read_text(encoding="utf-8")


def link(at: Path, to: Path) -> None:
    at.parent.mkdir(parents=True, exist_ok=True)
    try:
        at.symlink_to(to, target_is_directory=to.is_dir())
    except OSError:
        if not to.is_dir():
            pytest.skip("this account may not make links")
        import _winapi  # Windows lets everybody link a folder this way
        _winapi.CreateJunction(str(to), str(at))


@needs_rust
def test_a_linked_file_stays_linked(machines):
    for machine in machines:
        real = machine.root / "dotfiles.json"
        real.write_text("{}\n", encoding="utf-8")
        real.chmod(0o640)
        link(machine.config("claude-code", "user"), real)
    assert same(machines, "install", "--host", "claude-code", "--scope", "user", *PROGRAM)[0] == 0
    for machine in machines[1:]:
        real = machine.root / "dotfiles.json"
        assert machine.config("claude-code", "user").is_symlink()
        assert "cymatix-context" in real.read_text(encoding="utf-8")
        if sys.platform != "win32":
            assert real.stat().st_mode & 0o777 == 0o640


@needs_rust
@pytest.mark.parametrize("command, at", [
    (["install", "--host", "claude-code"], ".mcp.json"),
    (["install", "--host", "cursor", "--with-skill"], ".cursor/skills/cymatix-context/SKILL.md"),
    (["install", "--host", "cursor"], ".cursor"),
    (["install-skill", "--host", "claude-code"], ".claude/skills/cymatix-context/SKILL.md"),
    (["install-plugin", "--host", "antigravity", "--scope", "workspace"], ".agents/plugins/cymatix-context/plugin.json"),
])
def test_a_link_in_a_project_does_not_lead_out_of_it(machines, command, at):
    """A project somebody else made could else have any file of the user overwritten."""
    for machine in machines:
        outside = machine.home / ("folder" if at == ".cursor" else "precious")
        outside.mkdir() if at == ".cursor" else outside.write_text("{}\n", encoding="utf-8")
        link(machine.project / at, outside)
    before = [machine.files() for machine in machines]
    for args in (command, [*command, "--dry-run"]):
        code, _ = same(machines, *args)
        assert code == 1
        assert [machine.files() for machine in machines] == before
    # Inside it may lead anywhere.
    for machine in machines:
        (machine.project / at).unlink() if (machine.project / at).is_symlink() else (machine.project / at).rmdir()
        inside = machine.project / "inside"
        inside.mkdir() if at == ".cursor" else inside.write_text("{}\n", encoding="utf-8")
        link(machine.project / at, inside)
    assert same(machines, *command)[0] == 0


@needs_rust
def test_a_link_through_a_missing_folder_does_not_lead_out_either(machines):
    for machine in machines:
        (machine.home / "precious").write_text("{}\n", encoding="utf-8")
        (machine.project / ".claude/skills/cymatix-context").mkdir(parents=True)
        link(machine.project / ".claude/skills/cymatix-context/SKILL.md", Path("not-there/../../../../../home/precious"))
    before = [machine.files() for machine in machines]
    assert same(machines, "install-skill", "--host", "claude-code", only_code=True)[0] == 1
    assert [machine.files() for machine in machines] == before


@needs_rust
@pytest.mark.parametrize("to, code", [("plugin.json/../../../../../home/new", 1), ("../../../../home/new", 1), ("../../../new", 0)])
def test_a_folder_link_to_nowhere_yet(machines, to, code):
    """It leads somewhere once the folder is made, maybe by the install itself."""
    folder = ".agents/plugins/cymatix-context"
    for machine in machines:
        (machine.project / folder).mkdir(parents=True)
        try:
            (machine.project / folder / "skills").symlink_to(to, target_is_directory=True)
        except OSError:
            pytest.skip("this account may not make links")
        if code == 0:
            (machine.project / "new").mkdir()
    before = [machine.files() for machine in machines]
    assert same(machines, "install-plugin", "--host", "antigravity", "--scope", "workspace", *PROGRAM, only_code=True)[0] == code
    if code:
        assert [machine.files() for machine in machines] == before
    else:
        same_files(machines)


@needs_rust
def test_links_in_a_circle_are_refused(machines):
    rust = machines[1]
    a, b = rust.project / "a", rust.project / ".mcp.json"
    link(b, a)
    a.symlink_to(b)
    assert rust.run("install", "--host", "claude-code", *PROGRAM)[0] == 1
    assert a.is_symlink() and b.is_symlink()
