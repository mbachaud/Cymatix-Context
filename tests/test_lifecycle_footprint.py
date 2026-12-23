"""Listing what Cymatix has on a machine, and what happens to each thing."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from cymatix_context.cli import cmd_mcp, output
from cymatix_context.config import CymatixConfig, LaneConfig
from cymatix_context.lifecycle import footprint, processes
from cymatix_context.lifecycle.footprint import collect
from cymatix_context.lifecycle.install_kind import InstallKind
from cymatix_context.lifecycle.processes import CymatixProc
from cymatix_context.plugins.account import EMAIL_KEY, TOKEN_KEY, KeyringUnavailable
from cymatix_context.store_settings import store_companions
from tests.lifecycle_helpers import make_roots, no_real_machine  # noqa: F401


METRICS = '{"prompt_tokens": 1, "completion_tokens": 2, "first_seen_at": 3.0}'


class Tokens:
    def __init__(self, values=(), unavailable=False):
        self.values, self.unavailable = dict(values), unavailable

    def get(self, key):
        if self.unavailable:
            raise KeyringUnavailable("no keyring")
        return self.values.get(key)

    def delete(self, key):
        self.values.pop(key, None)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    for var in ("CYMATIX_TRACE_PATH", "CYMATIX_CONFIG", "CYMATIX_GENOME_PATH"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path / "home" / "AppData" / "Roaming"))
    monkeypatch.setattr(footprint, "nssm_service_state", lambda: "absent")
    monkeypatch.setattr(footprint.shutil, "which", lambda *_a, **_k: None)


def put(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def put_store(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE genes (gene_id TEXT)")
    conn.commit()
    conn.close()
    return path


def listing(roots, **kw):
    kw.setdefault("config", CymatixConfig())
    kw.setdefault("kind", InstallKind.PIP)
    kw.setdefault("procs", [])
    kw.setdefault("token_store", Tokens())
    return collect(roots, **kw)


def fate(fp, path: Path):
    """(action, reason) of the item that covers *path*, or None."""
    hits = [(i.action, i.reason) for i in fp.items if path in i.paths]
    assert len(hits) <= 1, hits
    return hits[0] if hits else None


def removed(fp):
    return {p for i in fp.items if i.action == "remove" for p in i.paths}


def covers(paths, target: Path) -> bool:
    return any(target == p or p in target.parents for p in paths)


def user_data(roots):
    """One of everything the user would miss."""
    genome = put_store(roots.cwd / "genomes/main/genome.db")
    return [
        genome, put(genome.with_name("genome.db-wal")), put(genome.with_name("genome.db.tagidx")),
        put(genome.with_name("genome.db.tantivy") / "seg.bin"), put(genome.with_name("metrics.json"), METRICS),
        put(genome.parent / "traces" / "packets.jsonl"), put(genome.parent / "traces" / ".trace_key"),
        put(roots.state / "vault" / "note.md"), put(roots.state / "lanes/staging/vault/note.md"),
        put(roots.state / "bench" / "runs" / "r.json"), put(roots.state / "shared/inbox/todo.md"),
        put(roots.cwd / "cymatix.toml"),
    ]


def test_store_companions(tmp_path):
    db = put(tmp_path / "genome.db")
    want = {put(tmp_path / f"genome.db{s}") for s in
            ("-wal", "-shm", "-journal", ".cymatix.json", ".tagidx", ".tagidx.old-12-34", ".tantivy.tmp-9")}
    (tmp_path / "genome.db.tantivy").mkdir()
    want.add(tmp_path / "genome.db.tantivy")
    for other in ("genome.db.bak", "genome2.db-wal", "notes.txt", "metrics.json"):
        put(tmp_path / other)
    assert set(store_companions(db)) == want


def test_default_keeps_all_user_data(tmp_path):
    roots = make_roots(tmp_path)
    data = user_data(roots)
    fp = listing(roots)
    assert not [p for p in data if covers(removed(fp), p)]
    kept = {p for i in fp.items if i.action == "keep" for p in i.paths}
    for path in (roots.cwd / "genomes/main/genome.db", roots.state / "vault", roots.state / "bench",
                 roots.state / "lanes/staging/vault", roots.cwd / "cymatix.toml",
                 roots.cwd / "genomes/main/traces", roots.state / "shared/inbox"):
        assert covers(kept, path), path


def test_unknown_file_in_launcher_state_is_kept(tmp_path):
    roots = make_roots(tmp_path)
    mine = put(roots.launcher_state / "start-mine.bat")
    put(roots.launcher_state / "state.json", "{}")
    fp = listing(roots)
    assert fate(fp, mine) == ("keep", "not recognised")
    assert roots.launcher_state / "state.json" in removed(fp)


def test_known_state_is_removed_by_name(tmp_path):
    roots = make_roots(tmp_path)
    known = [put(roots.state / n) for n in ("mem_sync_state.json", "mcp_targets.json")]
    known += [put(roots.launcher_state / n) for n in (
        "state.json", "cymatix.log", "cymatix-stage.log", "headroom.log", "launcher.log.3",
        "selected_genome.json")]
    known.append(put(roots.launcher_state / "stage-state.json", '{"cymatix_pid": null}'))
    known += [put(roots.state / d / "a.json").parent for d in (
        "shared/outbox", "shared/signals", "lanes/stage/shared/signals")]
    (roots.state / "shared" / "inbox").mkdir()
    unknown = [put(roots.state / n) for n in (
        "shared/handoffs/x.md", "lanes/stage/notes.txt", "mine.txt", "launcher/old/state.json")]
    fp = listing(roots)
    assert set(known) | {roots.state / "shared" / "inbox"} == removed(fp)
    assert [i.kind for i in fp.items if i.action == "remove"] == ["state"]
    kept = {p for i in fp.items if i.reason == "not recognised" for p in i.paths}
    assert all(covers(kept, p) for p in unknown)


@pytest.mark.parametrize("name", ["notes.log", "deploy.log.1", "terraform-state.json"])
def test_users_own_logs_and_state_files_are_kept(tmp_path, name):
    roots = make_roots(tmp_path)
    mine = put(roots.launcher_state / name, '{"version": 4}')
    assert fate(listing(roots), mine) == ("keep", "not recognised")


def test_moved_selection_folder_gives_up_only_the_selection(tmp_path):
    # CYMATIX_LAUNCHER_STATE_DIR moves one file; state and logs stay in ~/.cymatix.
    ops = tmp_path / "ops"
    roots = make_roots(tmp_path, selection_dir=ops)
    mine = [put(ops / n, "{}") for n in ("deploy.log", "terraform-state.json", "state.json", "launcher.log")]
    picked = put_store(tmp_path / "picked.db")
    selection = put(ops / "selected_genome.json", json.dumps({"genome_path": str(picked)}))
    state = put(roots.launcher_state / "state.json", "{}")
    fp = listing(roots, delete_data=True)
    assert removed(fp) == {selection, state, picked}
    [item] = [i for i in fp.items if selection in i.paths]
    assert str(selection) in item.label
    assert not [p for p in mine if fate(fp, p)]


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_macos_service_logs(tmp_path, platform):
    roots = make_roots(tmp_path, platform=platform)
    logs = {put(roots.home / "Library/Logs" / n) for n in ("cymatix-launcher.log", "cymatix-launcher.err.log")}
    put(roots.home / "Library/Logs/other.log")
    assert removed(listing(roots)) == (logs if platform == "darwin" else set())


def test_a_cymatix_parent_is_reported_and_blocks(tmp_path):
    fp = listing(make_roots(tmp_path), procs=[CymatixProc(5, "launcher", "parent")])
    [item] = [i for i in fp.items if i.kind == "process"]
    assert (item.action, item.blocking) == ("unchecked", True)
    assert "started this command" in item.reason


def test_any_keyring_error_is_could_not_check(tmp_path):
    class Broken(Tokens):
        def get(self, key):
            raise RuntimeError("backend crashed")
    [item] = [i for i in listing(make_roots(tmp_path), token_store=Broken()).items if i.kind == "account"]
    assert item.action == "unchecked"


def test_metrics_file_beside_a_store(tmp_path):
    roots = make_roots(tmp_path)
    db = put_store(roots.cwd / "genomes/main/genome.db")
    metrics = put(db.with_name("metrics.json"), '{"accuracy": 0.9}')
    assert metrics not in removed(listing(roots, delete_data=True))
    put(metrics, METRICS)
    fp = listing(roots, delete_data=True)
    assert metrics in removed(fp)
    assert "metrics.json" in next(i.label for i in fp.items if db in i.paths)


def test_linked_state_folder_is_not_entered(tmp_path):
    roots = make_roots(tmp_path)
    put(tmp_path / "elsewhere" / "state.json")
    roots.state.mkdir(parents=True)
    _link(roots.launcher_state, tmp_path / "elsewhere")
    assert removed(listing(roots)) == set()


def _link(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except OSError:
        if not (os.name == "nt" and target.is_dir()):
            pytest.skip("cannot create links here")
        import _winapi
        _winapi.CreateJunction(str(target), str(link))


def _config(tmp_path, roots):
    cfg = CymatixConfig()
    cfg.lanes = [LaneConfig(name="staging", port=11442, genome_path="genomes/staging/genome.db")]
    return cfg


def test_delete_data_lists_config_lanes_and_selection(tmp_path):
    roots = make_roots(tmp_path)
    data = user_data(roots)
    lane = put_store(roots.cwd / "genomes/staging/genome.db")
    picked = put_store(tmp_path / "picked" / "mine.db")
    put(roots.launcher_state / "selected_genome.json", json.dumps({"genome_path": str(picked)}))
    fp = listing(roots, config=_config(tmp_path, roots), delete_data=True)
    gone = removed(fp)
    keep = {roots.cwd / "cymatix.toml", roots.state / "bench" / "runs" / "r.json"}
    assert [p for p in [*data, lane, picked] if not covers(gone, p)] == sorted(
        keep, key=[*data, lane, picked].index)


def test_delete_data_leaves_neighbours(tmp_path):
    roots = make_roots(tmp_path)
    user_data(roots)
    main = roots.cwd / "genomes/main"
    others = [put(main / n) for n in ("notes.txt", "other.db", "genome.db.bak", "traces/mine.txt")]
    fp = listing(roots, delete_data=True)
    assert not [p for p in others if covers(removed(fp), p)]


def test_delete_data_skips_links_memory_and_shard_routers(tmp_path):
    roots = make_roots(tmp_path)
    cfg = CymatixConfig()
    cfg.genome.path = ":memory:"
    assert not [i for i in listing(roots, config=cfg, delete_data=True).items if i.kind == "store"]

    real = put_store(tmp_path / "real" / "genome.db")
    _link(roots.cwd / "linked", real.parent)
    cfg.genome.path = "linked/genome.db"
    fp = listing(roots, config=cfg, delete_data=True)
    assert fate(fp, roots.cwd / "linked" / "genome.db") == ("keep", "is a link")

    cfg.genome.path = "shards/main.genome.db"
    routed = put_store(roots.cwd / "shards" / "main.genome.db")
    action, reason = fate(listing(roots, config=cfg, delete_data=True), routed)
    assert action == "keep" and "shard" in reason


@pytest.mark.parametrize("make", ["text", "empty", "folder", "other-database"])
def test_delete_data_only_takes_real_stores(tmp_path, make):
    # A wrong or planted [genome] path can name any file.
    roots = make_roots(tmp_path)
    path = tmp_path / "docs" / "thesis.docx"
    if make == "folder":
        put(path / "chapter.txt")
    elif make == "other-database":
        path.parent.mkdir()
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE photos (id)")
        conn.commit()
        conn.close()
    else:
        put(path, "text" if make == "text" else "")
    put(path.parent / "traces" / "packets.jsonl")
    cfg = CymatixConfig()
    cfg.genome.path = str(path)
    fp = listing(roots, config=cfg, delete_data=True)
    assert fate(fp, path) == ("keep", "not a Cymatix store")
    assert removed(fp) == set()


def test_store_whose_tables_are_still_in_the_wal_is_real(tmp_path):
    db = tmp_path / "genome.db"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE genes (gene_id TEXT)")
    conn.commit()
    before = sorted(p.name for p in tmp_path.iterdir())
    assert footprint.is_store(db)
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    conn.close()


def test_sync_roots_are_never_listed(tmp_path):
    roots = make_roots(tmp_path)
    src = put(tmp_path / "project" / "a.py").parent
    cfg = CymatixConfig()
    cfg.sync.enabled, cfg.sync.roots = True, [str(src)]
    fp = listing(roots, config=cfg, delete_data=True)
    assert not [i for i in fp.items if any(src == p or src in p.parents for p in i.paths)]


def test_plugins_and_their_staging_folder(tmp_path):
    roots = make_roots(tmp_path)
    put(roots.plugin_dir / "pro" / "plugin.json")
    staging = put(roots.plugin_dir.parent / ".cymatix-plugin-staging" / "x").parent
    mine = put(roots.plugin_dir.parent / "pro" / "data.db").parent
    fp = listing(roots)
    assert {roots.plugin_dir, staging} <= removed(fp)
    assert fate(fp, mine) == ("keep", "not recognised")


def test_custom_plugin_dir_is_kept(tmp_path):
    roots = make_roots(tmp_path)
    custom = put(tmp_path / "myplugins" / "a" / "plugin.json").parent.parent
    cfg = CymatixConfig()
    cfg.plugins.dir = str(custom)
    assert fate(listing(roots, config=cfg, delete_data=True), custom)[0] == "keep"


def test_custom_vault_is_kept_even_with_delete_data(tmp_path):
    roots = make_roots(tmp_path)
    custom = put(tmp_path / "obsidian" / "n.md").parent
    cfg = CymatixConfig()
    cfg.vault.path = str(custom)
    assert fate(listing(roots, config=cfg, delete_data=True), custom)[0] == "keep"


# -- MCP entries, skills, plugin bundles -----------------------------------


def _mcp(tmp_path, *args, action="install"):
    assert cmd_mcp.run([action, *args, "--workspace", str(tmp_path / "work"),
                        "--home", str(tmp_path / "home")]) == output.EXIT_OK


def test_mcp_entries_by_owner(tmp_path):
    roots = make_roots(tmp_path)
    put(roots.home / ".cursor" / "mcp.json", json.dumps({"mcpServers": {
        "cymatix-context": {"command": "python", "args": ["-m", "cymatix_context.mcp_server"]},
        "cymatix-context-app": {"command": "/gone/cymatix-engine", "args": ["mcp"]},
        "cymatix-context-mine": {"command": "node"}}}))
    def actions(kind):
        return {i.ref.name: i.action for i in listing(roots, kind=kind).items if i.kind == "mcp"}
    assert actions(InstallKind.PIP) == {
        "cymatix-context": "remove", "cymatix-context-app": "keep", "cymatix-context-mine": "keep"}
    assert actions(InstallKind.DESKTOP) == {
        "cymatix-context": "keep", "cymatix-context-app": "remove", "cymatix-context-mine": "keep"}


def test_unreadable_host_config_blocks_only_if_it_mentions_us(tmp_path):
    roots = make_roots(tmp_path)
    put(roots.home / ".cursor" / "mcp.json", "{ broken cymatix-context")
    put(roots.home / ".kimi" / "mcp.json", "{ broken")
    got = {i.paths[0].parent.name: (i.action, i.blocking) for i in listing(roots).items if i.kind == "mcp"}
    assert got == {".cursor": ("unchecked", True), ".kimi": ("unchecked", False)}


def test_config_backups_are_kept(tmp_path):
    roots = make_roots(tmp_path)
    _mcp(tmp_path, "--host", "cursor", "--scope", "user")
    _mcp(tmp_path, "--host", "cursor", "--scope", "user")
    [backup] = (roots.home / ".cursor").glob("*.bak-*")
    assert fate(listing(roots), backup)[0] == "keep"


def test_skills_are_removed_only_when_unchanged(tmp_path):
    roots = make_roots(tmp_path)
    _mcp(tmp_path, "--host", "cline", action="install-skill")
    _mcp(tmp_path, "--host", "cursor", "--scope", "user", action="install-skill")
    same = roots.home / ".cline/skills/cymatix-context/SKILL.md"
    edited = roots.home / ".cursor/skills/cymatix-context/SKILL.md"
    edited.write_text("my version", encoding="utf-8")
    fp = listing(roots)
    assert fate(fp, same)[0] == "remove"
    assert fate(fp, edited)[0] == "keep"


def test_skill_from_an_older_version_is_known_by_its_record(tmp_path, monkeypatch):
    from cymatix_context.integrations import host_profiles
    roots = make_roots(tmp_path)
    monkeypatch.setattr(host_profiles, "load_canonical_skill_text", lambda: "older text\n")
    _mcp(tmp_path, "--host", "cline", action="install-skill")
    monkeypatch.undo()
    monkeypatch.setattr(footprint, "nssm_service_state", lambda: "absent")
    path = roots.home / ".cline/skills/cymatix-context/SKILL.md"
    assert fate(listing(roots), path)[0] == "remove"


def test_a_projects_own_skill_file_is_not_ours_to_take(tmp_path):
    from cymatix_context.integrations.host_profiles import load_canonical_skill_text
    roots = make_roots(tmp_path)
    tracked = put(roots.cwd / ".claude/skills/cymatix-context/SKILL.md", load_canonical_skill_text())
    assert fate(listing(roots), tracked) is None
    assert fate(listing(roots, workspaces=[roots.cwd]), tracked)[0] == "remove"


def test_plugin_bundle_goes_as_one(tmp_path):
    roots = make_roots(tmp_path)
    for _ in range(2):  # the second run leaves backups inside the bundle
        _mcp(tmp_path, "--host", "antigravity", action="install-plugin")
    bundle = roots.home / ".gemini/config/plugins/cymatix-context"
    fp = listing(roots)
    assert fate(fp, bundle)[0] == "remove"
    assert not [i for i in fp.items if i.kind in ("mcp", "config") and covers([bundle], i.paths[0])]

    mine = put(bundle / "mine.md")
    fp = listing(roots)
    assert fate(fp, bundle)[0] == "keep" and not covers(removed(fp), mine)
    assert [i.action for i in fp.items if i.kind == "mcp"] == ["remove"]


# -- other installs --------------------------------------------------------


def _full_shared(roots):
    put(roots.plugin_dir / "pro" / "plugin.json")
    put(roots.observability / "loki" / "x")
    put(roots.launcher_state / "state.json", "{}")
    return Tokens({TOKEN_KEY: "t"})


def test_other_install_keeps_shared_state(tmp_path):
    roots = make_roots(tmp_path)
    tokens = _full_shared(roots)
    engine = put(tmp_path / "apps2" / "cymatix-engine")
    put(roots.home / ".cursor" / "mcp.json", json.dumps({"mcpServers": {
        "cymatix-context": {"command": str(engine), "args": ["mcp"]}}}))
    own_binary = put(roots.native_otel / "loki" / "loki").parent
    fp = listing(roots, token_store=tokens, procs=[
        CymatixProc(4, "server", "this", 11437), CymatixProc(5, "launcher", "other"),
        CymatixProc(6, "server", "unknown", 11439)])
    assert "pid 5" in fp.other_install
    assert str(engine) in listing(roots, token_store=tokens).other_install  # the entry alone is enough
    assert {i.kind for i in fp.items if i.action == "remove"} == {"telemetry"}
    assert removed(fp) == {own_binary}
    assert {i.ref.pid: i.action for i in fp.items if i.kind == "process"} == {
        4: "stop", 5: "keep", 6: "keep"}
    for kind in ("state", "plugins", "account", "mcp"):
        assert [i.action for i in fp.items if i.kind == kind] == ["keep"], kind


@pytest.mark.parametrize("kind,setup", [
    (InstallKind.PIP, lambda r, t, m: put(r.desktop_app_dirs[0] / "resources/engine/cymatix-engine")),
    (InstallKind.DESKTOP, lambda r, t, m: m.setattr(footprint.shutil, "which", lambda *_a, **_k: str(t / "cymatix"))),
])
def test_other_kind_of_install_is_noticed(tmp_path, monkeypatch, kind, setup):
    roots = make_roots(tmp_path)
    setup(roots, tmp_path, monkeypatch)
    assert listing(roots, kind=kind).other_install


def test_our_own_kind_is_not_another_install(tmp_path):
    roots = make_roots(tmp_path)
    put(roots.desktop_app_dirs[0] / "resources/engine/cymatix-engine")
    assert listing(roots, kind=InstallKind.DESKTOP).other_install is None


def test_stale_desktop_data_is_not_an_install(tmp_path):
    roots = make_roots(tmp_path, platform="win32")
    data = put(Path(roots.appdata) / "Cymatix" / "genomes/main/genome.db")
    fp = listing(roots, delete_data=True)
    assert fp.other_install is None
    assert not covers(removed(fp), data)
    assert fate(fp, Path(roots.appdata) / "Cymatix")[0] == "keep"


def test_unknown_server_is_stopped_when_alone(tmp_path):
    fp = listing(make_roots(tmp_path), procs=[CymatixProc(6, "server", "unknown", 11437)])
    assert [i.action for i in fp.items if i.kind == "process"] == ["stop"]


def test_server_without_a_pid_blocks(tmp_path):
    fp = listing(make_roots(tmp_path), procs=[CymatixProc(0, "server", "unknown", 11437)])
    [item] = [i for i in fp.items if i.kind == "process"]
    assert (item.action, item.blocking) == ("unchecked", True) and "11437" in item.label


def test_missing_psutil_is_said(tmp_path, monkeypatch):
    monkeypatch.setattr(processes, "have_psutil", lambda: False)
    [item] = [i for i in listing(make_roots(tmp_path)).items if i.kind == "process"]
    assert (item.action, item.blocking) == ("unchecked", False)


def test_ports_come_from_config_lanes_and_launcher_state(tmp_path, monkeypatch):
    roots = make_roots(tmp_path)
    put(roots.launcher_state / "state.json", '{"cymatix_port": 12000}')
    put(roots.launcher_state / "bad-state.json", "[")
    seen = []
    monkeypatch.setattr(processes, "find", lambda r, ports: seen.extend(ports) or [])
    listing(roots, config=_config(tmp_path, roots), procs=None)
    assert sorted(seen) == [11437, 11442, 12000]


# -- shortcuts, account, services, leftovers -------------------------------


@pytest.mark.parametrize("target,action", [
    ("pkg/start-cymatix-tray.bat", "remove"), ("other/start.bat", "keep"), (None, "keep")])
def test_shortcut_needs_our_target(tmp_path, target, action):
    roots = make_roots(tmp_path)
    lnk = put(roots.shortcut_dirs[0] / "Cymatix.lnk")
    fp = listing(roots, shortcut_target=lambda p: str(tmp_path / target) if target else None)
    assert fate(fp, lnk)[0] == action


@pytest.mark.parametrize("key", [TOKEN_KEY, EMAIL_KEY])
def test_account(tmp_path, key):
    def account(tokens):
        return [i.action for i in listing(make_roots(tmp_path), token_store=tokens).items
                if i.kind == "account"]
    assert account(Tokens({key: "v"})) == ["remove"]
    assert account(Tokens()) == []


def test_token_without_keyring(tmp_path):
    roots = make_roots(tmp_path)
    def account():
        [i] = [i for i in listing(roots, token_store=Tokens(unavailable=True)).items if i.kind == "account"]
        return i.action, i.blocking
    assert account() == ("unchecked", False)
    put(roots.plugin_dir / "pro" / "plugin.json")
    assert account() == ("unchecked", True)


UNITS = {"linux": ".config/systemd/user/cymatix-launcher.service",
         "darwin": "Library/LaunchAgents/io.cymatix.launcher.plist"}


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_service_file(tmp_path, platform):
    roots = make_roots(tmp_path, platform=platform)
    unit = put(roots.home / UNITS[platform], "ExecStart=%h/x/cymatix-launcher --no-browser\n")
    fp = listing(roots)
    assert fate(fp, unit)[0] == "remove" and fp.other_install is None


def test_service_of_another_install_is_kept(tmp_path):
    roots = make_roots(tmp_path)
    if os.name == "nt":
        pytest.skip("systemd paths are POSIX")
    theirs = put(tmp_path / "venv2/bin/cymatix-launcher", "#!/usr/lib/other/python\n")
    unit = put(roots.home / UNITS["linux"], f"ExecStart={theirs} --no-browser\n")
    fp = listing(roots)
    assert fate(fp, unit)[0] == "keep" and fp.other_install
    theirs.write_text(f"#!{roots.prefix}/bin/python\n", encoding="utf-8")  # pip --user puts scripts elsewhere
    assert fate(listing(roots), unit)[0] == "remove"


@pytest.mark.parametrize("state,want", [
    ("present", [("manual", False)]), ("absent", []), ("unknown", [("unchecked", False)])])
def test_nssm_service(tmp_path, monkeypatch, state, want):
    monkeypatch.setattr(footprint, "nssm_service_state", lambda: state)
    fp = listing(make_roots(tmp_path, platform="win32"))
    assert [(i.action, i.blocking) for i in fp.items if i.kind == "service"] == want


def test_docker_and_helix_are_manual(tmp_path):
    roots = make_roots(tmp_path)
    compose = put(roots.package_root / "deploy/otel/docker-compose.yml")
    helix = put(roots.home / ".helix" / "x").parent
    fp = listing(roots)
    assert any(i.action == "manual" and f'docker compose -f "{compose}" down -v' in i.label for i in fp.items)
    assert fate(fp, helix)[0] == "manual"


def test_native_telemetry_goes_by_name(tmp_path):
    roots = make_roots(tmp_path)
    gone = {put(roots.native_otel / "grafana/bin/grafana-server").parent.parent,
            put(roots.native_otel / ".install-complete"),
            put(roots.native_otel / "configs/tempo.yaml")}
    for name in ("README.md", "configs/.gitkeep"):
        put(roots.native_otel / name)
    data = put(roots.observability / "loki" / "x").parent.parent
    assert removed(listing(roots)) == gone | {data}


def test_sizes_do_not_follow_links(tmp_path):
    roots = make_roots(tmp_path)
    put(tmp_path / "big" / "f", "x" * 5000)
    put(roots.observability / "a", "x" * 10)
    _link(roots.observability / "l", tmp_path / "big")
    [item] = [i for i in listing(roots).items if i.kind == "telemetry"]
    assert item.size < 1000


def test_package_line_is_last(tmp_path):
    roots = make_roots(tmp_path)
    user_data(roots)
    last = listing(roots).items[-1]
    assert (last.kind, last.action) == ("package", "manual")
    assert "pip uninstall cymatix-context" in last.label


def test_clean_machine_has_nothing_to_do(tmp_path):
    fp = listing(make_roots(tmp_path))
    assert [i for i in fp.items if i.action in ("stop", "remove", "unchecked")] == []
