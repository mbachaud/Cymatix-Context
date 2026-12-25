"""The Rust tagger uses the word lists of the Python one."""
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_exported_words_are_current():
    # In its own process: the lists grow when a test sets CYMATIX_TAGGER_EXTRA_*.
    code = "import sys; from scripts.parity import tagger_vectors as t; sys.exit(t.WORDS.read_text(encoding='utf-8') != t.words_json())"
    done = subprocess.run([sys.executable, "-c", code], cwd=REPO, timeout=60, capture_output=True, text=True,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == 0, "run: python scripts/parity/tagger_vectors.py\n" + done.stderr
