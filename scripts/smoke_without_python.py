"""The Rust version on a Linux without Python: install, ingest, ask, connect a chat, dashboard, update, uninstall.

    python scripts/smoke_without_python.py

This builds the program twice (0.0.1 and 0.0.2, with a throwaway key) and then
runs ``WITHIN`` in a sandbox of bubblewrap: the system's programs without any
Python, an empty home, and processes and a network of its own. So it touches
nothing of the computer and may run on one that is in use. Needs ``bwrap``,
``curl``, ``cargo``, ``cryptography`` and Node (which only serves the files).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import rust_release  # noqa: E402
from scripts.smoke_install import build, publish  # noqa: E402

SERVE = """const fs = require('node:fs'), path = require('node:path');
require('node:http').createServer((q, a) => fs.readFile(path.join(process.argv[2], decodeURI(q.url)), (e, data) => {
  a.writeHead(e ? 404 : 200); a.end(data);
})).listen(8123, '127.0.0.1');
"""

WITHIN = r"""
set -eu
step() { printf '\n=== %s\n' "$*"; }
fail() { printf 'FAILED: %s\n' "$*"; cat /tmp/*.log 2>/dev/null | tail -40; exit 1; }
has() { case "$2" in *"$1"*) printf 'ok: %s\n' "$3" ;; *) printf '%s\n' "$2" | tail -20; fail "$3" ;; esac; }
get() { curl --silent --show-error --fail --max-time 20 "$@"; }
until_up() { n=0; until get "$1" >/dev/null 2>&1; do n=$((n + 1)); [ $n -lt 150 ] || fail "$1 does not answer"; sleep 0.2; done; }

step "there is no Python here"
for name in python python3 python3.14 pip pip3 uv conda; do
  if command -v $name >/dev/null 2>&1; then fail "$name is here"; fi
done
[ -z "$(find / -xdev \( -name 'libpython*' -o -name 'python3*' \) -type f -size +0 2>/dev/null)" ] || fail "parts of a Python are here"
echo "ok: neither the program nor its library"

/harness/node /harness/serve.js /tmp/site > /tmp/site.log 2>&1 &
mkdir -p /tmp/site; cp -r /harness/site1/. /tmp/site/
until_up http://127.0.0.1:8123/latest/download/manifest.json
export CYMATIX_RELEASES_URL=http://127.0.0.1:8123

step "install"
sh /harness/install.sh
export PATH="$HOME/.local/bin:$PATH"
has 0.0.1 "$(cymatix --version)" "the first version is installed"

step "the dashboard, which starts the server"
mkdir "$HOME/work"; cd "$HOME/work"
cymatix launcher --headless > /tmp/launcher.log 2>&1 &
launcher=$!
until_up http://127.0.0.1:11438/
has "<title>" "$(get http://127.0.0.1:11438/)" "the dashboard is there"
until_up http://127.0.0.1:11437/health
has '"cymatix"' "$(get http://127.0.0.1:11437/health)" "its server is the Rust one"

step "ingest and ask"
printf '# Tides\n\nThe moon raises two tides a day in most harbours.\n' > note.md
cymatix ingest note.md
ask() { get -H 'content-type: application/json' -d '{"query": "How many tides a day are there?", "ignore_delivered": true}' http://127.0.0.1:11437/context; }
has "two tides" "$(ask)" "the server answers from the file"
has "two tides" "$(cymatix query 'How many tides a day are there?')" "so does the command"

step "connect a chat"
mkdir -p "$HOME/.cursor"
cymatix mcp install --host cursor --scope user
has cymatix "$(cat "$HOME/.cursor/mcp.json")" "the chat starts the program"
said=$({
  echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"test","version":"1"}}}'
  echo '{"jsonrpc":"2.0","method":"notifications/initialized"}'
  echo '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"cymatix_context","arguments":{"query":"How many tides a day are there?"}}}'
  sleep 5
} | cymatix mcp serve 2>/tmp/mcp.log)
has "two tides" "$said" "and gets the answer from it"

step "update"
rm -rf /tmp/site/*; cp -r /harness/site2/. /tmp/site/
cymatix update --yes
has 0.0.2 "$(cymatix --version)" "the second version is there"
n=0; until get http://127.0.0.1:11437/health 2>/dev/null | grep -q '"0.0.2"'; do n=$((n + 1)); [ $n -lt 150 ] || fail "the server is not the new one"; sleep 0.2; done
echo "ok: the server is the new one"
has "two tides" "$(ask)" "the store is still there"

step "uninstall"
cymatix uninstall --yes
if get http://127.0.0.1:11437/health >/dev/null 2>&1; then fail "the server still runs"; fi
if get http://127.0.0.1:11438/ >/dev/null 2>&1; then fail "the dashboard still runs"; fi
if ps -eo args | grep -v bwrap | grep -E '(^|/)cymatix( |$)'; then fail "something still runs"; fi
echo "ok: nothing runs"
has '"mcpServers": {}' "$(cat "$HOME/.cursor/mcp.json")" "the chat is disconnected"
[ -s genomes/main/genome.db ] || fail "the store is gone"
echo "left in the home folder:"; find "$HOME" -type f | sort
if find "$HOME" -type f \( -name cymatix -o -name 'cymatix.*' -o -name '.cymatix-*' \) ! -name cymatix.toml | grep .; then fail "the program is still there"; fi
[ ! -e "$HOME/.cymatix" ] || fail "~/.cymatix is still there"
echo "ok: only the store, the settings and the note are left"
"""


def without_python() -> list[str]:
    """What hides every Python below ``/usr``."""
    hidden: list[str] = []
    for folder in ("/usr/bin", "/usr/local/bin", "/usr/sbin"):
        if Path(folder).is_dir():
            files = [p for p in Path(folder).iterdir() if p.name.startswith(("python", "pip3", "pip-", "pypy")) or p.name == "pip"]
            hidden += [x for p in files if not p.is_symlink() for x in ("--ro-bind", "/dev/null", str(p))]
    for library in Path("/usr/lib").rglob("libpython*"):
        if not library.is_symlink():
            hidden += ["--ro-bind", "/dev/null", str(library)]
    for folder in Path("/usr/lib").glob("python3*"):
        hidden += ["--tmpfs", str(folder)]
    for folder in ("/usr/local", "/usr/share/python3"):
        if Path(folder).is_dir():
            hidden += ["--tmpfs", folder]
    return hidden


def main() -> int:
    if not sys.platform.startswith("linux") or not shutil.which("bwrap"):
        raise SystemExit("smoke_without_python.py needs Linux and bubblewrap")
    node = shutil.which("node") or sys.exit("node is needed to serve the files")
    base = Path(tempfile.mkdtemp(prefix="cymatix-nopy-")).resolve()
    try:
        private, public = rust_release.keypair()
        os.environ[rust_release.KEY] = private
        for number in "12":
            publish(base / f"site{number}", build(f"0.0.{number}", public, base), f"0.0.{number}")
        shutil.copy2(ROOT / "scripts/install.sh", base)
        shutil.copy2(Path(node).resolve(), base / "node")
        (base / "serve.js").write_text(SERVE, encoding="utf-8")
        (base / "within.sh").write_text(WITHIN, encoding="utf-8")
        command = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv", "--ro-bind", "/usr", "/usr", *without_python(),
                   "--symlink", "usr/bin", "/bin", "--symlink", "usr/sbin", "/sbin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
                   "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--dir", "/home/someone", "--ro-bind", str(base), "/harness",
                   "--setenv", "HOME", "/home/someone", "--setenv", "PATH", "/usr/bin:/bin", "--chdir", "/home/someone", "sh", "/harness/within.sh"]
        return subprocess.run(command, timeout=600, stdin=subprocess.DEVNULL).returncode
    finally:
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
