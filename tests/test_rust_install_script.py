"""The install scripts of ``cymatix``, into a made-up home, without the PATH of the user.

Needs ``CYMATIX_RS`` or a built ``cymatix``. The whole way with an update is
``scripts/smoke_install.py``, for CI only.
"""
from __future__ import annotations

import functools
import http.server
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

import pytest

from scripts import rust_release
from tests.test_rust_ingest_command import BINARY

pytestmark = pytest.mark.skipif(BINARY is None, reason="no cymatix program")
ROOT = Path(__file__).resolve().parents[1]
WINDOWS = sys.platform == "win32"
CPU = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(platform.machine().lower(), "x64")
SYSTEM = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux") + f"-{CPU}"
NAME = "cymatix" + (".exe" if WINDOWS else "")


class Quiet(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        # As if a release led to an address that is not encrypted.
        if self.path.startswith("/latest/download/") and (Path(self.directory) / "leads-away").exists():
            self.send_response(302)
            self.send_header("Location", self.path.replace("/latest/download/", "/download/v0.0.1/"))
            self.end_headers()
        else:
            super().do_GET()

    def log_message(self, *args):
        pass


@pytest.fixture
def world(tmp_path):
    """A release server, and an install into a folder beside it."""
    site, home = tmp_path / "site", tmp_path / "home with space"
    home.mkdir()
    folder = site / "latest/download"
    rust_release.archive(Path(BINARY), "0.0.1", SYSTEM, folder)
    rust_release.manifest(folder, "0.0.1")
    shutil.copytree(folder, site / "download/v0.0.1")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(site)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {**os.environ, "HOME": str(home), "LOCALAPPDATA": str(home), "XDG_DATA_HOME": str(home / "share"),
           "CYMATIX_RELEASES_URL": f"http://127.0.0.1:{server.server_address[1]}",
           # The script says when another one comes first.
           "PATH": os.pathsep.join(p for p in os.environ["PATH"].split(os.pathsep) if not (Path(p) / NAME).exists())}
    target = home / "bin"

    def install(*more, **changed):
        option = "-Dir" if WINDOWS else "--dir"
        if WINDOWS:
            command = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "scripts/install.ps1"), "-NoPath"]
        else:
            command = ["sh", str(ROOT / "scripts/install.sh")]
        done = subprocess.run([*command, option, str(target), *more], env={**env, **changed}, capture_output=True, text=True,
                              timeout=120, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return done.returncode, done.stdout + done.stderr

    yield install, target, folder, home
    server.shutdown()


def there(target):
    return sorted(p.name for p in target.iterdir()) if target.exists() else []


def test_it_installs_and_installs_again(world):
    install, target, _, home = world
    for more in ((), ("-Version" if WINDOWS else "--version", "0.0.1")):
        code, said = install(*more)
        assert code == 0, said
        assert there(target) == [".cymatix-install.json", NAME]
        assert json.loads((target / ".cymatix-install.json").read_text())["installed_by"].startswith("install.")
    version = subprocess.run([str(target / NAME), "--version"], capture_output=True, text=True, timeout=60,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    assert version.startswith("cymatix ") and version.strip() in said
    if not WINDOWS:
        assert (home / ".local/bin/cymatix").resolve() == (target / NAME).resolve()


def test_what_is_wrong_installs_nothing(world):
    install, target, folder, _ = world
    listed = folder / "manifest.json"
    good = listed.read_text(encoding="utf-8")
    for wrong, word in ((re.sub(r'"sha256": "\w+"', '"sha256": "' + "0" * 64 + '"', good), "hash"),
                        (good.replace(SYSTEM, "amiga-68k"), "no program"), (good.replace("cymatix-0.0.1", "../x"), "no program")):
        listed.write_text(wrong, encoding="utf-8")
        code, said = install()
        assert code != 0 and word in said, said
        assert there(target) == []
    listed.write_text(good, encoding="utf-8")
    (folder.parents[1] / "leads-away").touch()
    assert install()[0] != 0
    (folder.parents[1] / "leads-away").unlink()
    assert there(target) == []
    assert install(CYMATIX_RELEASES_URL="http://example.com")[0] != 0
    assert install("-Version" if WINDOWS else "--version", "../x")[0] != 0
    assert install("-Version" if WINDOWS else "--version", "9.9.9")[0] != 0
    assert there(target) == []


@pytest.mark.skipif(WINDOWS, reason="a link is only made elsewhere")
def test_another_program_of_that_name_stays(world):
    install, _, _, home = world
    other = home / ".local/bin/cymatix"
    other.parent.mkdir(parents=True)
    other.write_text("mine")
    code, said = install()
    assert code == 0 and "stays" in said
    assert other.read_text() == "mine"


@pytest.mark.skipif(WINDOWS, reason="a link is only made elsewhere")
def test_a_link_of_pipx_stays_and_our_own_is_renewed(world):
    """pipx and uv put links there too, and the Python version has a command of this name."""
    install, target, _, home = world
    python = home / "pipx/venvs/cymatix-context/bin/cymatix"
    python.parent.mkdir(parents=True)
    python.write_text("#!/v/bin/python\n")
    link = home / ".local/bin/cymatix"
    link.parent.mkdir(parents=True)
    link.symlink_to(python)
    code, said = install()
    assert code == 0 and "is another program and stays" in said and str(target / NAME) in said
    assert link.resolve() == python.resolve()
    link.unlink()
    link.symlink_to(target / NAME)
    code, said = install()
    assert code == 0 and "is another program" not in said
    assert link.resolve() == (target / NAME).resolve()


def test_a_command_that_comes_first_on_the_path_is_named(world):
    install, target, _, home = world
    first = home / "python-env"
    first.mkdir()
    other = first / NAME
    shutil.copy2(BINARY, other)
    code, said = install(PATH=os.pathsep.join([str(first), os.environ["PATH"]]))
    assert code == 0, said
    assert str(other) in said and "comes first" in said
    code, said = install()
    assert "comes first" not in said


def test_the_signed_list_and_the_wheel(tmp_path, monkeypatch):
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    private, public = rust_release.keypair()
    program = tmp_path / "program"
    program.write_bytes(b"a program")
    rust_release.archive(program, "1.2.3", "linux-x64", tmp_path)
    rust_release.archive(program, "1.2.3", "windows-x64", tmp_path)
    monkeypatch.setenv(rust_release.KEY, private)
    listed = rust_release.manifest(tmp_path, "1.2.3")
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(public)).verify((tmp_path / "manifest.sig").read_bytes(), listed.read_bytes())
    assert set(json.loads(listed.read_text())["archives"]) == {"linux-x64", "windows-x64"}
    # An old signature must not stay beside a new list.
    monkeypatch.delenv(rust_release.KEY)
    rust_release.manifest(tmp_path, "1.2.3")
    assert not (tmp_path / "manifest.sig").exists()
    wheel = rust_release.wheel(program, "1.2.3", "linux-x64", tmp_path)
    with zipfile.ZipFile(wheel) as zipped:
        names = zipped.namelist()
        assert "cymatix_context-1.2.3.data/scripts/cymatix" in names and not [n for n in names if n.endswith(".py")]
        assert zipped.getinfo(names[0]).external_attr >> 16 & 0o111
