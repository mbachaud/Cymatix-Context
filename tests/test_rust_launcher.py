"""The Rust launcher shows and does what Python's does (``scripts/parity/launcher_check.py``)."""
from __future__ import annotations

import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("jinja2", reason="launcher extra not installed")
pytest.importorskip("psutil", reason="launcher extra not installed")

from cymatix_context.launcher import installer
from scripts.parity import launcher_check, launcher_vectors
from scripts.parity.client import NO_WINDOW, clean_env
from tests.test_rust_ingest_command import BINARY

needs_rust = pytest.mark.skipif(BINARY is None, reason="no cymatix-rs program")


def test_the_recorded_answers_are_up_to_date():
    assert launcher_vectors.OUT.read_text(encoding="utf-8") == launcher_vectors.text(), "run python scripts/parity/launcher_vectors.py"


@needs_rust
def test_both_dashboards_show_and_do_the_same(capsys):
    assert launcher_check.check(Path(BINARY)) == 0, capsys.readouterr().out


def service(home: Path, *args: str) -> subprocess.CompletedProcess:
    env = clean_env({"HOME": str(home), "USERPROFILE": str(home)})
    return subprocess.run([str(BINARY), "launcher", *args], env=env, cwd=home, capture_output=True, text=True, encoding="utf-8",
                          timeout=60, creationflags=NO_WINDOW, check=False)


@needs_rust
@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such file")
def test_the_file_that_starts_it_at_login(tmp_path, monkeypatch):
    ours, theirs = tmp_path / "ours", tmp_path / "theirs"
    ours.mkdir()
    theirs.mkdir()
    assert service(ours, "install-service", "--dry-run").returncode == 0
    assert not list(ours.rglob("*cymatix*launcher*"))
    done = service(ours, "install-service", "--port", "4711")
    assert done.returncode == 0, done.stderr

    monkeypatch.setattr(Path, "home", lambda: theirs)
    monkeypatch.setattr(installer, "find_launcher_binary", lambda: Path("/x/cymatix-launcher"))
    is_done, said = installer.install_service(port=4711)
    assert is_done and done.stdout.strip() == said.replace(str(theirs), str(ours)).strip()

    target = installer.target_path(installer.current_platform())
    python, rust = target.read_text(encoding="utf-8"), (ours / target.relative_to(theirs)).read_text(encoding="utf-8")
    program = os.path.realpath(BINARY)
    if sys.platform == "darwin":
        a, b = plistlib.loads(python.replace(str(theirs), str(ours)).encode()), plistlib.loads(rust.encode())
        assert (a.pop("ProgramArguments"), b.pop("ProgramArguments")) == (["/x/cymatix-launcher", "--no-browser"], [program, "launcher", "--no-browser"])
        assert a == b
    else:
        def lines(text: str) -> list:
            return [line for line in text.splitlines() if not line.startswith("#")]

        assert [re.sub(r"^ExecStart=.*", "", line) for line in lines(python)] == [re.sub(r"^ExecStart=.*", "", line) for line in lines(rust)]
        assert f"ExecStart={program} launcher --no-browser" in lines(rust)

    is_done, said = installer.uninstall_service()
    done = service(ours, "uninstall-service")
    assert is_done and done.returncode == 0 and done.stdout.strip() == said.replace(str(theirs), str(ours)).strip()
    assert service(ours, "uninstall-service").returncode == 1
