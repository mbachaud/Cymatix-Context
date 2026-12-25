"""What Python's ``uninstall`` lists in made-up homes, for the Rust version.

    python scripts/parity/uninstall_vectors.py    # writes rust/cymatix/tests/data/uninstall_vectors.json

``tests/test_rust_uninstall.py`` fails when the file is out of date. Each case has the files of a home, then every item
with what happens to it. ``ROOT`` stands for the folder all of it is in. The program itself is left out: how it goes away
is where the two versions differ.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cymatix_context.config import load_config
from cymatix_context.lifecycle import footprint, processes
from cymatix_context.lifecycle.install_kind import InstallKind
from cymatix_context.lifecycle.roots import Roots
from cymatix_context.integrations.host_profiles import load_canonical_skill_text

REPO = Path(__file__).resolve().parents[2]
OUT = REPO / "rust" / "cymatix" / "tests" / "data" / "uninstall_vectors.json"

#: A text that stands for a store, and one for the skill as it is shipped.
STORE, SKILL = "STORE", "SKILL"
METRICS = '{"prompt_tokens": 1, "completion_tokens": 2, "first_seen_at": 3.0}'
STATE, LAUNCHER, DATA = "home/.cymatix/", "home/.cymatix/launcher/", "data/cymatix/"
MAIN = "work/genomes/main/"
OURS = {"command": "python", "args": ["-m", "cymatix_context.mcp_server"]}


def _servers(**entries: Any) -> str:
    return json.dumps({"mcpServers": {name.replace("_", "-"): entry for name, entry in entries.items()}})


def cases() -> List[Dict[str, Any]]:
    user = {MAIN + "genome.db": STORE, MAIN + "genome.db-wal": "", MAIN + "genome.db.tagidx": "x", MAIN + "genome.db.tantivy/seg.bin": "x",
            MAIN + "genome.db.tagidx.old-12-34": "x", MAIN + "metrics.json": METRICS, MAIN + "traces/packets.jsonl": "x", MAIN + "traces/packets-1.jsonl": "x",
            MAIN + "traces/.trace_key": "x", STATE + "vault/note.md": "x", STATE + "lanes/staging/vault/note.md": "x", STATE + "bench/runs/r.json": "x",
            STATE + "shared/inbox/todo.md": "x", "work/cymatix.toml": ""}
    near = {MAIN + name: "x" for name in ("notes.txt", "other.db", "genome.db.bak", "traces/mine.txt", "traces/packets.txt")}
    known = {**{STATE + n: "x" for n in ("mem_sync_state.json", "mcp_targets.json.tmp", "shared/outbox/a.json", "shared/signals/a.json", "lanes/stage/shared/signals/a")},
             **{LAUNCHER + n: "x" for n in ("state.json", "cymatix.log", "cymatix-stage.log", "headroom.log", "launcher.log.3", "selected_genome.json", "state_1_2.tmp")},
             LAUNCHER + "stage-state.json": '{"cymatix_pid": null}'}
    unknown = {STATE + n: "x" for n in ("shared/handoffs/x.md", "lanes/stage/notes.txt", "mine.txt", "launcher/old/state.json", "launcher/start.bat",
                                        "launcher/notes.log", "launcher/deploy.log.1", "launcher/launcher.log.x")}
    lanes = "[[lanes]]\nname = 'staging'\nport = 11442\ngenome_path = 'genomes/staging/genome.db'\n"
    chats = {"home/.cursor/mcp.json": _servers(cymatix_context=OURS, cymatix_context_app={"command": "/gone/cymatix-engine", "args": ["mcp"]},
                                                cymatix_context_mine={"command": "node"}, cymatix_context_url={"url": "http://127.0.0.1:11441/mcp"}, other={"command": "x"}),
             "home/.kimi/mcp.json": "{ broken", "home/.codex/config.toml": "broken = cymatix-context [", "work/.mcp.json": _servers(cymatix_context=OURS),
             "home/.cursor/mcp.json.bak-20261224-120000-123456": "{}", "home/.cursor/mcp.json.bak-mine": "{}"}
    bundle = "home/.gemini/config/plugins/cymatix-context/"
    plugin = {bundle + "plugin.json": '{"name": "cymatix-context"}', bundle + "mcp_config.json": _servers(cymatix_context=OURS), bundle + "skills/cymatix-context/SKILL.md": SKILL,
              bundle + "plugin.json.bak-20261224-120000-123456": "{}"}
    skills = {"home/.cline/skills/cymatix-context/SKILL.md": SKILL, "home/.cursor/skills/cymatix-context/SKILL.md": "my version",
              "work/.claude/skills/cymatix-context/SKILL.md": SKILL}
    shared = {DATA + "plugins/pro/plugin.json": "x", DATA + ".cymatix-plugin-staging/x": "x", DATA + "pro/data.db": "x",
              "data/cymatix-context/observability/loki/x": "x", "data/helix-context/x": "x", "home/.helix/x": "x", LAUNCHER + "state.json": "{}",
              STATE + "vault/n.md": "x"}
    app = {"apps/Cymatix/resources/engine/cymatix-engine": "x"}

    return [
        {"name": "nothing"},
        {"name": "user data stays", "files": user},
        {"name": "user data goes when asked", "files": {**user, **near}, "delete_data": True},
        {"name": "what we know is told from what we do not", "files": {**known, **unknown}},
        {"name": "lanes and the chosen store", "config": lanes, "delete_data": True,
         "files": {**user, "work/genomes/staging/genome.db": STORE, "picked/mine.db": STORE, LAUNCHER + "selected_genome.json": '{"genome_path": "ROOT/picked/mine.db"}'}},
        {"name": "a path in the settings can name anything", "config": "[genome]\npath = 'ROOT/docs/thesis.docx'\n", "delete_data": True,
         "files": {"docs/thesis.docx": "text", "docs/traces/packets.jsonl": "x"}},
        {"name": "a divided store", "config": "[genome]\npath = 'shards/main.genome.db'\n", "delete_data": True, "files": {"work/shards/main.genome.db": STORE}},
        {"name": "a store in memory", "config": "[genome]\npath = ':memory:'\n", "delete_data": True},
        {"name": "traces and a vault elsewhere", "config": "[trace]\npath = 'ROOT/t'\n[vault]\npath = 'ROOT/obsidian'\n[plugins]\ndir = 'ROOT/mine'\n", "delete_data": True,
         "files": {MAIN + "genome.db": STORE, MAIN + "traces/packets.jsonl": "x", "t/packets.jsonl": "x", "t/other": "x", "obsidian/n.md": "x", "mine/a/plugin.json": "x"}},
        {"name": "someone else's metrics", "delete_data": True, "files": {MAIN + "genome.db": STORE, MAIN + "metrics.json": '{"accuracy": 0.9}'}},
        {"name": "chat programs", "files": chats},
        {"name": "a plugin of ours in a chat program", "files": plugin},
        {"name": "the same with a file of the user", "files": {**plugin, bundle + "mine.md": "x"}},
        {"name": "skills", "files": skills},
        {"name": "skills of a named project", "files": skills, "projects": ["work"]},
        {"name": "shared folders", "files": shared, "tokens": ["account-token"]},
        {"name": "with the desktop app", "files": {**shared, **app, **chats, **skills, **plugin}, "tokens": ["account-email"]},
        {"name": "no keyring", "tokens": None},
        {"name": "no keyring, but plugins", "files": {DATA + "plugins/pro/plugin.json": "x"}, "tokens": None},
        {"name": "macos", "platform": "darwin",
         "files": {"home/Library/Logs/cymatix-launcher.log": "x", "home/Library/Logs/cymatix-launcher.err.log": "x", "home/Library/Logs/other.log": "x",
                   "home/Library/LaunchAgents/io.cymatix.launcher.plist": "x", "home/Library/LaunchAgents/com.swiftwing21.cymatix-launcher.plist": "x",
                   "home/Library/Application Support/Cymatix/x": "x"}},
        {"name": "linux", "files": {"home/Library/Logs/cymatix-launcher.log": "x", "home/.config/Cymatix/x": "x",
                                    "home/.config/systemd/user/cymatix-launcher.service": "ExecStart=%h/x/cymatix-launcher --no-browser\n"}},
        {"name": "windows with a service", "platform": "win32", "service": True, "files": {"home/AppData/Roaming/Cymatix/genomes/main/genome.db": STORE}},
        {"name": "windows does not say", "platform": "win32", "service": None},
        {"name": "the choice of a store elsewhere", "choice": "ops", "delete_data": True,
         "files": {**{"ops/" + n: "{}" for n in ("deploy.log", "state.json", "launcher.log")}, "picked.db": STORE, "ops/selected_genome.json": '{"genome_path": "ROOT/picked.db"}',
                   LAUNCHER + "state.json": "{}"}},
        {"name": "an empty inbox", "files": {STATE + "shared/inbox/": ""}},
    ]


def _fill(root: Path, files: Dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        if name.endswith("/"):
            path.mkdir(parents=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        if text == STORE:
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("CREATE TABLE genes (gene_id TEXT)")
        else:
            text = load_canonical_skill_text() if text == SKILL else text.replace("ROOT", root.as_posix())
            path.write_text(text, encoding="utf-8", newline="\n")


class _Tokens:
    def __init__(self, keys: Any) -> None:
        self.keys = keys

    def get(self, key: str) -> Any:
        if self.keys is None:
            raise RuntimeError("no keyring")
        return "x" if key in self.keys else None


def _listed(case: Dict[str, Any], root: Path) -> Dict[str, Any]:
    home = root / "home"
    for folder in ("home", "work", "venv", "pkg"):
        (root / folder).mkdir()
    files = dict(case.get("files", {}))
    if "config" in case:
        files["work/cymatix.toml"] = case["config"]
    # What lies in a log of SQLite would be read with the store.
    _fill(root, {name: text for name, text in files.items() if not name.endswith("-wal")})
    for name in files:
        if name.endswith("-wal"):
            (root / name).touch()
    launcher = home / ".cymatix" / "launcher"
    roots = Roots(
        home=home, state=home / ".cymatix", launcher_state=launcher, selection_dir=root / case["choice"] if "choice" in case else launcher,
        plugin_dir=root / "data/cymatix/plugins", observability=root / "data/cymatix-context/observability", native_otel=root / "pkg/tools/native-otel",
        shortcut_dirs=(), desktop_app_dirs=(root / "apps/Cymatix",), prefix=root / "venv", package_root=root / "pkg", cwd=root / "work",
        platform=case.get("platform", "linux"), appdata=str(home / "AppData" / "Roaming"))
    service = {True: "present", False: "absent", None: "unknown"}[case.get("service", False)]
    clean = {k: v for k, v in os.environ.items() if not k.startswith("CYMATIX_")}
    with mock.patch.dict(os.environ, clean, clear=True), mock.patch.object(footprint, "nssm_service_state", lambda: service), \
            mock.patch.object(processes, "have_psutil", lambda: True):
        config = load_config(str(root / "work/cymatix.toml"))
        found = footprint.collect(roots, config=config, kind=InstallKind.PIP, delete_data=case.get("delete_data", False), procs=[],
                                  workspaces=[root / p for p in case.get("projects", [])], token_store=_Tokens(case.get("tokens", [])))

    def plain(text: str) -> str:
        return text.replace(str(root), "ROOT").replace("\\", "/")

    items = [{"kind": i.kind, "action": i.action, "label": plain(i.label), "paths": sorted(plain(str(p)) for p in i.paths), "blocking": i.blocking,
              # Why a file cannot be read is said in the words of each language.
              "reason": "" if "not readable" in i.reason else plain(i.reason)} for i in found.items if i.kind != "package"]
    return {"items": sorted(items, key=lambda i: (i["kind"], i["label"])), "other_install": plain(found.other_install) if found.other_install else None}


def text() -> str:
    out = []
    for case in cases():
        with tempfile.TemporaryDirectory() as folder:
            out.append({**case, "listed": _listed(case, Path(folder).resolve())})
    return json.dumps(out, indent=1) + "\n"


if __name__ == "__main__":
    logging.disable()
    OUT.write_text(text(), encoding="utf-8", newline="\n")
    print(OUT, OUT.stat().st_size)
