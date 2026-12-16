"""
Tests for the deprecated cymatix_context.encoding.headroom_bridge import path.

The Kompress, log, diff and code compressors it used to dispatch to were
removed; the module now re-exports the model-free splice trim from
``encoding/splice_trim.py``. These tests pin the old import names and the
trim's shortcut and truncation behavior through that path. The "Kompress is
never called" check lives in tests/test_splice_trim_only.py.
"""

from __future__ import annotations

from cymatix_context.encoding.headroom_bridge import (
    compress_text,
    is_headroom_available,
)


class TestCompressTextShortcuts:
    def test_empty_content_returns_empty(self):
        assert compress_text("", target_chars=1000) == ""

    def test_content_under_budget_returns_unchanged(self):
        short = "def foo(): return 42"
        assert compress_text(short, target_chars=1000) == short

    def test_content_exactly_at_budget_returns_unchanged(self):
        content = "x" * 500
        assert compress_text(content, target_chars=500) == content

    def test_none_content_type_is_accepted(self):
        out = compress_text("hello world " * 200, target_chars=100, content_type=None)
        assert isinstance(out, str)
        assert 0 < len(out) <= 100


class TestTrim:
    def test_over_budget_content_is_prefix_cut(self):
        content = "a" * 3000
        out = compress_text(content, target_chars=1000, content_type=["python"])
        assert out == content[:1000]

    def test_trim_strips_whitespace(self):
        content = "   " + "word " * 500
        out = compress_text(content, target_chars=1000)
        assert not out.startswith(" ")

    def test_content_type_does_not_change_the_cut(self):
        content = "line of text\n" * 400
        cuts = {compress_text(content, target_chars=300, content_type=d)
                for d in (None, ["log"], ["diff"], ["python", "code"], ["markdown"])}
        assert len(cuts) == 1

    def test_long_and_odd_content_does_not_crash(self):
        for content in ("\x01\x02\x03 weird characters " * 50,
                        "The quick brown fox jumps over the lazy dog. " * 500):
            out = compress_text(content, target_chars=200)
            assert isinstance(out, str) and 0 < len(out) <= 200


def test_is_headroom_available_is_always_false():
    assert is_headroom_available() is False
