"""``cymatix query | program`` must work where a pipe's default encoding is an
old code page: on Windows, answers with a ◇ in their header made it crash."""
from __future__ import annotations

import io
import os
import subprocess
import sys

import pytest

from cymatix_context.cli import dispatcher, output

TEXT = "◇ straße 文\n"


def _stream(encoding: str, tty: bool = False) -> io.TextIOWrapper:
    stream = io.TextIOWrapper(io.BytesIO(), encoding=encoding)
    stream.isatty = lambda: tty  # type: ignore[method-assign]
    return stream


@pytest.mark.parametrize("encoding", ["cp1252", "ascii", "utf-8"])
def test_a_pipe_gets_utf_8(monkeypatch, encoding):
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    out, err = _stream(encoding), _stream(encoding)
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    output.use_utf_8_in_pipes()
    for stream in (out, err):
        stream.write(TEXT)
        stream.flush()
        assert stream.buffer.getvalue().decode("utf-8").replace("\r\n", "\n") == TEXT


@pytest.mark.parametrize("tty,asked", [(True, None), (False, "cp1252")])
def test_a_console_and_a_chosen_encoding_are_left_alone(monkeypatch, tty, asked):
    if asked:
        monkeypatch.setenv("PYTHONIOENCODING", asked)
    else:
        monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    out = _stream("cp1252", tty)
    monkeypatch.setattr(sys, "stdout", out)
    output.use_utf_8_in_pipes()
    assert out.encoding == "cp1252"


def test_a_replaced_stream_is_left_alone(monkeypatch):
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", None)  # pythonw has none
    output.use_utf_8_in_pipes()


def test_a_query_can_be_piped(tmp_path):
    (tmp_path / "billing.md").write_text("# Billing\n\nPayments are due after 30 days.\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CYMATIX_", "PYTHONIOENCODING", "PYTHONUTF8"))}
    env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.dirname(dispatcher.__file__)))

    def cymatix(*args):
        return subprocess.run([sys.executable, "-m", "cymatix_context.cli", *args], cwd=tmp_path, env=env,
                              capture_output=True, timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    assert cymatix("ingest", "billing.md").returncode == 0
    answer = cymatix("query", "when are payments due?")
    assert answer.returncode == 0, answer.stderr.decode("utf-8", "replace")
    assert "30 days" in answer.stdout.decode("utf-8")
