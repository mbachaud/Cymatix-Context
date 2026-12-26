"""The Rust launcher shows and does what Python's does (``scripts/parity/launcher_check.py``)."""
from __future__ import annotations

import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.parity import launcher_check, recorded, tape
from scripts.parity.client import NO_WINDOW, clean_env
from tests.test_rust_ingest_command import BINARY

needs_rust = pytest.mark.skipif(BINARY is None, reason="no cymatix program")


@needs_rust
def test_both_dashboards_show_and_do_the_same(capsys):
    assert launcher_check.check(Path(BINARY)) == 0, capsys.readouterr().out


def service(home: Path, *args: str) -> subprocess.CompletedProcess:
    env = clean_env({"HOME": str(home), "USERPROFILE": str(home)})
    return subprocess.run([str(BINARY), "launcher", *args], env=env, cwd=home, capture_output=True, text=True, encoding="utf-8",
                          timeout=60, creationflags=NO_WINDOW, check=False)


@needs_rust
@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such file")
def test_the_file_that_starts_it_at_login(tmp_path):
    home = tmp_path / "ours"
    home.mkdir()
    names = recorded.Names([(home, "HOMEFOLDER")], {})

    def python():
        """What Python's launcher writes and says, for a launcher at /x/cymatix-launcher."""
        from cymatix_context.launcher import installer
        theirs = tmp_path / "theirs"
        theirs.mkdir()
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(Path, "home", lambda: theirs)
            patch.setattr(installer, "find_launcher_binary", lambda: Path("/x/cymatix-launcher"))
            is_done, said = installer.install_service(port=4711)
            target = installer.target_path(installer.current_platform())
            text = target.read_text(encoding="utf-8")
            is_gone, bye = installer.uninstall_service()
        assert is_done and is_gone
        named = recorded.Names([(theirs, "HOMEFOLDER")], {})
        return {"path": target.relative_to(theirs).as_posix(), "text": named(text), "said": [named(said).strip(), named(bye).strip()]}

    theirs = tape.answer("install-service", python)
    assert service(home, "install-service", "--dry-run").returncode == 0
    assert not list(home.rglob("*cymatix*launcher*"))
    done = service(home, "install-service", "--port", "4711")
    assert done.returncode == 0, done.stderr
    assert names(done.stdout).strip() == theirs["said"][0]

    text = (home / theirs["path"]).read_text(encoding="utf-8")
    program = os.path.realpath(BINARY)
    if sys.platform == "darwin":
        a, b = plistlib.loads(theirs["text"].encode()), plistlib.loads(names(text).encode())
        assert (a.pop("ProgramArguments"), b.pop("ProgramArguments")) == (["/x/cymatix-launcher", "--no-browser"], [program, "launcher", "--no-browser"])
        assert a == b
    else:
        def lines(text: str) -> list:
            return [re.sub(r"^ExecStart=.*", "", line) for line in text.splitlines() if not line.startswith("#")]

        assert lines(theirs["text"]) == lines(names(text))
        assert f"ExecStart={program} launcher --no-browser" in text.splitlines()

    done = service(home, "uninstall-service")
    assert done.returncode == 0 and names(done.stdout).strip() == theirs["said"][1]
    assert service(home, "uninstall-service").returncode == 1
