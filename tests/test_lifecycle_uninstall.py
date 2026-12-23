"""Carrying out an uninstall and checking that nothing was left."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from cymatix_context.config import CymatixConfig
from cymatix_context.lifecycle import footprint, uninstall
from cymatix_context.lifecycle.footprint import Footprint, Item, collect
from cymatix_context.lifecycle.install_kind import InstallKind
from cymatix_context.lifecycle.mcp_entries import find_entries
from cymatix_context.lifecycle.processes import CymatixProc
from cymatix_context.plugins.account import EMAIL_KEY, TOKEN_KEY
from tests.lifecycle_helpers import make_roots, no_real_machine  # noqa: F401
from tests.test_lifecycle_footprint import UNITS, Tokens, _env, _link, put, put_store  # noqa: F401


class Machine:
    """A fake machine: real files under tmp_path, fake processes and commands."""

    def __init__(self, tmp_path, *, procs=(), tokens=None, delete_data=False, unstoppable=(), **roots):
        self.roots = make_roots(tmp_path, **roots)
        self.procs, self.unstoppable = list(procs), set(unstoppable)
        self.tokens = tokens or Tokens()
        self.delete_data = delete_data
        self.log: list = []
        self.rc = 0

    def collect(self) -> Footprint:
        return collect(self.roots, config=CymatixConfig(), kind=InstallKind.PIP,
                       delete_data=self.delete_data, procs=list(self.procs), token_store=self.tokens,
                       shortcut_target=lambda p: str(self.roots.package_root / "x.bat"))

    def stop(self, proc):
        self.log.append(f"stop {proc.kind}")
        if proc.pid in self.unstoppable:
            return f"pid {proc.pid} is still running"
        self.procs = [p for p in self.procs if p.pid != proc.pid]
        return None

    def run(self, cmd, **kw):
        assert kw.get("timeout")
        self.log.append(" ".join(map(str, cmd)))
        return subprocess.CompletedProcess(cmd, self.rc, "", "bus error" if self.rc else "")

    def uninstall(self):
        self.steps: list = []
        return uninstall.execute(self.collect(), recollect=self.collect, stop=self.stop,
                                 token_store=self.tokens, run=self.run, on_step=self.steps.append)


PROCS = [CymatixProc(1, "mcp", "this"), CymatixProc(2, "telemetry", "this"),
         CymatixProc(3, "server", "this", 11437), CymatixProc(4, "launcher", "this")]


def furnish(m: Machine) -> dict:
    r = m.roots
    entry = {"command": "python", "args": ["-m", "cymatix_context.mcp_server"]}
    return {
        "mcp": put(r.home / ".cursor/mcp.json", json.dumps({"mcpServers": {"cymatix-context": entry}})),
        "state": put(r.launcher_state / "state.json", "{}"),
        "plugins": put(r.plugin_dir / "pro/plugin.json"),
        "telemetry": put(r.observability / "loki/x"),
        "shortcut": put(r.shortcut_dirs[0] / "Cymatix.lnk"),
        "store": put_store(r.cwd / "genomes/main/genome.db"),
        "vault": put(r.state / "vault/n.md"),
    }


def test_order(tmp_path, monkeypatch):
    m = Machine(tmp_path, procs=PROCS, tokens=Tokens({TOKEN_KEY: "t"}), delete_data=True)
    files = furnish(m)
    put(m.roots.home / UNITS["linux"])
    real_remove, real_entry, real_delete = (
        uninstall.remove_path, uninstall.remove_entry, Tokens.delete)
    monkeypatch.setattr(uninstall, "remove_path", lambda p: m.log.append(p) or real_remove(p))
    monkeypatch.setattr(uninstall, "remove_entry", lambda e: m.log.append("entry") or real_entry(e))
    monkeypatch.setattr(Tokens, "delete", lambda s, k: m.log.append("token") or real_delete(s, k))
    assert m.uninstall().exit_code() == 0
    want = ["systemctl --user disable --now cymatix-launcher.service", m.roots.home / UNITS["linux"],
            "systemctl --user daemon-reload", "stop launcher", "stop server", "stop telemetry",
            "stop mcp", "entry", files["shortcut"], m.roots.plugin_dir, "token",
            m.roots.observability, files["state"], files["store"], m.roots.state / "vault"]
    assert [x for x in dict.fromkeys(m.log) if x in want] == want


def test_everything_ours_goes_and_user_data_stays(tmp_path):
    m = Machine(tmp_path, procs=PROCS)
    files = furnish(m)
    report = m.uninstall()
    assert (report.exit_code(), report.failed) == (0, [])
    assert {k for k, p in files.items() if p.exists()} == {"mcp", "store", "vault"}
    assert find_entries(m.roots) == ([], [])
    assert {i.kind for i in report.kept} >= {"store", "vault"}
    assert [i.kind for i in report.manual] == ["package"]
    assert not m.roots.launcher_state.exists()  # emptied folders go too


def test_no_empty_folders_are_left(tmp_path):
    m = Machine(tmp_path)
    furnish(m)
    (m.roots.state / "vault" / "n.md").unlink()
    (m.roots.state / "vault").rmdir()
    put(m.roots.state / "lanes/stage/shared/signals/s.json")
    m.uninstall()
    assert not m.roots.state.exists()
    assert not m.roots.plugin_dir.parent.exists()
    assert not m.roots.observability.parent.exists()


@pytest.mark.parametrize("pid,safe,gone", [
    (3, {"state", "store", "vault", "plugins"}, {"telemetry", "shortcut"}),   # server
    (4, {"state", "store", "vault", "plugins"}, {"telemetry", "shortcut"}),   # launcher
    (2, {"telemetry"}, {"state", "store", "vault", "plugins", "shortcut"}),   # telemetry
])
def test_failed_stop_protects_its_files(tmp_path, pid, safe, gone):
    m = Machine(tmp_path, procs=PROCS, unstoppable=[pid], delete_data=True)
    files = furnish(m)
    report = m.uninstall()
    assert report.exit_code() == 1
    assert any(f"pid {pid}" in f for f in report.failed)
    assert all(files[k].exists() for k in safe)
    assert not any(files[k].exists() for k in gone)
    assert find_entries(m.roots) == ([], [])


def test_server_we_cannot_identify_protects_its_files(tmp_path):
    m = Machine(tmp_path, procs=[CymatixProc(0, "server", "unknown", 11437)], delete_data=True)
    files = furnish(m)
    assert m.uninstall().exit_code() == 1
    assert files["store"].exists() and files["state"].exists()
    assert "stop server" not in m.log


def test_running_under_our_own_launcher_protects_its_files(tmp_path):
    m = Machine(tmp_path, procs=[CymatixProc(4, "launcher", "parent")], delete_data=True)
    files = furnish(m)
    assert m.uninstall().exit_code() == 1
    assert files["store"].exists() and files["state"].exists() and m.log == []


def test_respawned_mcp_process_is_stopped(tmp_path):
    m = Machine(tmp_path, procs=[CymatixProc(1, "mcp", "this")])
    furnish(m)
    real_stop = m.stop

    def stop(proc):
        real_stop(proc)
        if proc.pid == 1:
            m.procs.append(CymatixProc(9, "mcp", "this"))
    m.stop = stop
    report = m.uninstall()
    assert m.log == ["stop mcp", "stop mcp"] and m.procs == []
    assert report.exit_code() == 0


def test_locked_file_is_reported_and_the_rest_goes(tmp_path, monkeypatch):
    m = Machine(tmp_path)
    furnish(m)
    locked = put(m.roots.observability / "grafana/locked.db")
    real = os.unlink

    def unlink(path, *a, **kw):
        if os.path.basename(path) == "locked.db":
            raise PermissionError(13, "in use", str(path))
        return real(path, *a, **kw)
    monkeypatch.setattr(os, "unlink", unlink)
    report = m.uninstall()
    assert report.exit_code() == 1
    assert any("locked.db" in f and "in use" in f for f in report.failed)
    assert locked.exists() and not (m.roots.observability / "loki").exists()
    assert not m.roots.plugin_dir.exists()


def test_leftover_after_recollect_fails():
    ghost = Item("state", "~/.cymatix", "remove", (Path("/nope/ghost"),))
    report = uninstall.execute(Footprint([]), recollect=lambda: Footprint([ghost]), on_step=lambda s: None)
    assert report.exit_code() == 1 and any("~/.cymatix" in f for f in report.failed)


def test_failed_entry_keeps_the_record_of_where_it_is(tmp_path):
    m = Machine(tmp_path)
    m.roots.state.mkdir(parents=True)
    config = put(tmp_path / "proj/.codex/config.toml", 'mcp_servers = { cymatix-context = { '
                 'command = "python", args = ["-m", "cymatix_context.mcp_server"] } }\n')
    record = put(m.roots.state / "mcp_targets.json",
                 json.dumps([{"host": "codex", "path": str(config)}]))
    report = m.uninstall()
    assert report.exit_code() == 1 and record.exists()
    assert any(str(config) in f for f in report.failed)


@pytest.mark.parametrize("plugin,code", [(False, 0), (True, 1)])
def test_unchecked_token(tmp_path, plugin, code):
    m = Machine(tmp_path, tokens=Tokens(unavailable=True))
    if plugin:
        put(m.roots.plugin_dir / "pro/plugin.json")
    report = m.uninstall()
    assert [i.kind for i in report.unchecked] == ["account"]
    assert report.exit_code() == code


def test_token_and_email_are_both_deleted(tmp_path):
    m = Machine(tmp_path, tokens=Tokens({TOKEN_KEY: "t", EMAIL_KEY: "e"}))
    assert m.uninstall().exit_code() == 0
    assert m.tokens.values == {}


def test_failing_keyring_is_reported(tmp_path, monkeypatch):
    m = Machine(tmp_path, tokens=Tokens({TOKEN_KEY: "t"}))
    monkeypatch.setattr(Tokens, "delete", lambda s, k: (_ for _ in ()).throw(RuntimeError("locked")))
    report = m.uninstall()
    assert report.exit_code() == 1 and any("locked" in f for f in report.failed)


def test_removal_does_not_follow_links(tmp_path):
    m = Machine(tmp_path)
    precious = put(tmp_path / "precious/data.txt")
    put(m.roots.observability / "a")
    _link(m.roots.observability / "link", precious.parent)
    assert m.uninstall().exit_code() == 0
    assert precious.exists() and not m.roots.observability.exists()


def test_link_swapped_in_after_listing(tmp_path):
    m = Machine(tmp_path)
    precious = put(tmp_path / "precious/data.txt")
    put(m.roots.observability / "a")
    listed = m.collect()
    (m.roots.observability / "a").unlink()
    m.roots.observability.rmdir()
    _link(m.roots.observability, precious.parent)
    report = uninstall.execute(listed, recollect=m.collect, stop=m.stop, token_store=m.tokens,
                               run=m.run, on_step=lambda s: None)
    assert precious.exists() and any("link" in f for f in report.failed)


def test_second_run_is_clean(tmp_path):
    m = Machine(tmp_path, procs=PROCS)
    furnish(m)
    m.uninstall()
    m.log.clear()
    assert not [i for i in m.collect().items if i.action in ("stop", "remove")]
    assert m.uninstall().exit_code() == 0 and m.log == []


def test_new_backup_is_named(tmp_path):
    m = Machine(tmp_path)
    furnish(m)
    m.uninstall()
    [backup] = (m.roots.home / ".cursor").glob("*.bak-*")
    assert any(str(backup) in s for s in m.steps)


@pytest.mark.parametrize("platform,commands", [
    ("linux", ["systemctl --user disable --now cymatix-launcher.service",
               "systemctl --user daemon-reload"]),
    ("darwin", ["launchctl unload {unit}"]),
])
def test_service_commands(tmp_path, platform, commands):
    m = Machine(tmp_path, platform=platform)
    unit = put(m.roots.home / UNITS[platform])
    seen = []
    real = m.run
    m.run = lambda cmd, **kw: seen.append(unit.exists()) or real(cmd, **kw)
    assert m.uninstall().exit_code() == 0
    assert m.log == [c.format(unit=unit) for c in commands]
    assert seen[0] is True and not unit.exists()


def test_service_that_will_not_stop_keeps_its_file(tmp_path):
    m = Machine(tmp_path)
    unit = put(m.roots.home / UNITS["linux"])
    m.rc = 1
    report = m.uninstall()
    assert report.exit_code() == 1 and unit.exists()
    assert any("bus error" in f for f in report.failed)


def test_machine_without_systemctl_just_drops_the_file(tmp_path):
    m = Machine(tmp_path)
    unit = put(m.roots.home / UNITS["linux"])
    m.run = lambda cmd, **kw: (_ for _ in ()).throw(FileNotFoundError(cmd[0]))
    assert m.uninstall().exit_code() == 0 and not unit.exists()


def test_skill_folder_goes_with_its_file(tmp_path):
    from cymatix_context.integrations.host_profiles import load_canonical_skill_text
    m = Machine(tmp_path)
    skill = put(m.roots.home / ".cline/skills/cymatix-context/SKILL.md", load_canonical_skill_text())
    assert m.uninstall().exit_code() == 0
    assert not skill.parent.exists() and skill.parent.parent.exists()
