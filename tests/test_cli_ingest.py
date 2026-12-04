"""Tests for `cymatix ingest`."""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from cymatix_context.api import IngestResult
from tests.conftest import run_cli as _run


@pytest.fixture
def fake_session():
    sess = MagicMock()
    sess.ingest.return_value = IngestResult(
        gene_ids=["gene-aaaa", "gene-bbbb"], chunks=2, bytes_written=128
    )
    return sess


def test_ingest_single_file(fake_session, tmp_path):
    src = tmp_path / "doc.txt"
    src.write_text("hello cymatix\n", encoding="utf-8")

    with patch("cymatix_context.cli.cmd_ingest.open_session", return_value=fake_session):
        rc, out, err = _run(["ingest", str(src), "--json"])
    assert rc == 0, err
    payload = json.loads(out)
    assert payload["files_processed"] == 1
    assert payload["gene_ids"] == ["gene-aaaa", "gene-bbbb"]
    assert payload["bytes_written"] == 128

    # The session.ingest was called once with the file contents.
    assert fake_session.ingest.call_count == 1
    args, kwargs = fake_session.ingest.call_args
    assert args == ("hello cymatix\n",) or kwargs.get("content") == "hello cymatix\n"


def test_ingest_directory_walks_top_level_files(fake_session, tmp_path):
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    (tmp_path / "b.md").write_text("b", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "c.txt").write_text("c", encoding="utf-8")

    with patch("cymatix_context.cli.cmd_ingest.open_session", return_value=fake_session):
        rc, out, err = _run(["ingest", str(tmp_path), "--json"])
    assert rc == 0, err
    payload = json.loads(out)
    assert payload["files_processed"] == 2   # a.txt + b.md, not sub/c.txt


def _many_session(errors_at=()):
    """A session whose ingest_many consumes the items lazily and records them."""
    sess = MagicMock()
    seen = []

    def _many(items, workers=1):
        from cymatix_context.context_manager import IngestManyResult
        out = []
        for i, (content, ct, md) in enumerate(items):
            seen.append((content, ct, md["path"], workers))
            out.append(IngestManyResult([], "ValueError: boom") if i in errors_at
                       else IngestManyResult([f"g-{i}"]))
        return out

    sess.ingest_many.side_effect = _many
    sess.seen = seen
    return sess


def test_workers_routes_through_ingest_many_in_file_order(tmp_path):
    for name in ("b.md", "a.txt", "c.py"):
        (tmp_path / name).write_text(f"content of {name}", encoding="utf-8")
    sess = _many_session(errors_at=(1,))
    with patch("cymatix_context.cli.cmd_ingest.open_session", return_value=sess):
        rc, out, err = _run(["ingest", str(tmp_path), "--json", "--workers", "3"])
    payload = json.loads(out)
    assert sess.ingest.call_count == 0
    paths = [p for _, _, p, _ in sess.seen]
    assert [p.rsplit("\\", 1)[-1].rsplit("/", 1)[-1] for p in paths] == ["a.txt", "b.md", "c.py"]
    assert {w for *_, w in sess.seen} == {3}
    assert [ct for _, ct, _, _ in sess.seen] == ["text", "text", "code"]
    assert payload["files_processed"] == 2 and payload["gene_ids"] == ["g-0", "g-2"]
    assert len(payload["errors"]) == 1 and payload["errors"][0]["file"].endswith("b.md")
    assert payload["bytes_written"] == len("content of a.txt") + len("content of c.py")
    assert rc == 1


def test_workers_zero_sizes_to_the_machine(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b", encoding="utf-8")
    monkeypatch.setattr("cymatix_context.parallel.auto_workers", lambda: 7)
    sess = _many_session()
    with patch("cymatix_context.cli.cmd_ingest.open_session", return_value=sess):
        rc, out, err = _run(["ingest", str(tmp_path), "--json", "--workers", "0"])
    assert rc == 0, err
    assert {w for *_, w in sess.seen} == {7}


def test_default_workers_keeps_the_one_at_a_time_path(fake_session, tmp_path):
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    with patch("cymatix_context.cli.cmd_ingest.open_session", return_value=fake_session):
        rc, out, err = _run(["ingest", str(tmp_path), "--json"])
    assert rc == 0, err
    assert fake_session.ingest.call_count == 1 and fake_session.ingest_many.call_count == 0


def test_ingest_returns_one_on_missing_path(tmp_path):
    rc, out, err = _run(["ingest", str(tmp_path / "missing.txt"), "--json"])
    assert rc == 1
    payload = json.loads(out)
    assert payload["ok"] is False
    assert "not found" in payload["error"].lower() or "no such" in payload["error"].lower()


def test_ingest_recursive_flag_walks_subdirs(fake_session, tmp_path):
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "c.txt").write_text("c", encoding="utf-8")

    with patch("cymatix_context.cli.cmd_ingest.open_session", return_value=fake_session):
        rc, out, err = _run(["ingest", str(tmp_path), "--recursive", "--json"])
    assert rc == 0, err
    payload = json.loads(out)
    assert payload["files_processed"] == 2  # a.txt + sub/c.txt


def test_ingest_rejects_single_file_with_unsupported_extension(tmp_path):
    """Single-file ingest must honor the extension filter — otherwise a
    user pointing at a binary file would silently ingest replacement chars."""
    bin_file = tmp_path / "blob.exe"
    bin_file.write_bytes(b"\x00\x01MZ\x90\x00\x03")

    rc, out, err = _run(["ingest", str(bin_file), "--json"])
    assert rc == 1
    payload = json.loads(out)
    assert payload["ok"] is False
    assert "no matching files" in payload["error"].lower()
