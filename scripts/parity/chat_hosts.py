"""Which chat programs Cymatix knows and where they keep their settings, for the Rust version.

    python scripts/parity/chat_hosts.py    # writes rust/cymatix/src/chats/hosts.json

``tests/test_rust_mcp_install.py`` fails when the file is out of date.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cymatix_context.cli import cmd_mcp
from cymatix_context.integrations import host_profiles

REPO = Path(__file__).resolve().parents[2]
OUT = REPO / "rust" / "cymatix" / "src" / "chats" / "hosts.json"
#: Its path depends on the system.
BY_SYSTEM = "claude-desktop"


def tables() -> dict:
    hosts = {
        host: {
            # A path under the home folder or the project.
            "config": scopes,
            "default_scope": cmd_mcp._DEFAULT_SCOPE.get(host, "workspace"),
            "format": cmd_mcp._HOST_FORMAT.get(host, "json"),
            "container": list(cmd_mcp.container_path(host)),
            "type": cmd_mcp._ENTRY_TYPE.get(host),
            "agent_kind": cmd_mcp._AGENT_KIND.get(host, host),
            "skill": cmd_mcp._SKILL_TARGETS.get(host, {}),
            "plugin": cmd_mcp._PLUGIN_TARGETS.get(host, {}),
            "plugin_default_scope": cmd_mcp._PLUGIN_DEFAULT_SCOPE.get(host, "user"),
        }
        for host, scopes in cmd_mcp._TARGETS.items()
    }
    status = [
        {
            "host": profile.id,
            "name": profile.display_name,
            "is_fallback": profile.id in host_profiles._FALLBACK_PROFILES,
            "configs": [] if profile.id == BY_SYSTEM else [[c.scope, c.relative_path] for c in profile.config_candidates],
            "skills": [[c.scope, c.relative_path] for c in profile.skill_candidates],
            "activation_record": profile.activation_record,
        }
        for profile in host_profiles.HOST_PROFILES
    ]
    desktop = {system: host_profiles._claude_desktop_relative_path(system) for system in ("win32", "darwin", "linux")}
    return {"hosts": hosts, "status": status, "claude_desktop": desktop}


def text() -> str:
    return json.dumps(tables(), indent=2) + "\n"


if __name__ == "__main__":
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text(), encoding="utf-8", newline="\n")
    print(OUT)
