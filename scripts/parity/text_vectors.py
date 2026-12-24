"""Record what Python's own text, number and random functions return.

    python scripts/parity/text_vectors.py      # writes rust/cymatix-core/tests/data/

The Rust engine has to repeat these exactly (rust/cymatix-core/src/pytext.rs and
pyrandom.rs). Floats are written with repr(), so no JSON parser rounds them.
Needs Python 3.12 or later, where sum() corrects rounding.
"""
from __future__ import annotations

import html
import json
import random
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from cymatix_context.accel import _STRIP_CHARS, estimate_tokens  # noqa: E402

OUT = REPO / "rust" / "cymatix-core" / "tests" / "data" / "text_vectors.json"
STORE = REPO / "tests" / "parity" / "store.db"

EVERY_CHAR = [chr(c) for c in range(sys.maxunicode + 1) if not 0xD800 <= c <= 0xDFFF]
SPACES = [c for c in EVERY_CHAR if c.isspace()]

EDGE_TEXT = [
    "", " ", "a", "A", "\n", "\r\n", "\r", "a\r\nb\rc\nd", "a\n\nb\n", "\n\n", "one\x0btwo\x0cthree",
    "one\x1ctwo\x1dthree\x1efour\x1ffive", "one\x85two\u2028three\u2029four", "\x1f padded \x1c",
    "\u00a0no-break\u00a0", "\u200bzero width\u200b", "\ufeffbom", "\u3000wide\u3000",
    "ΑΣ", "ΑΣ ΒΣ.", "ΑΣΑ", "Σ", "ΑΣ\u0301", "Α\u00adΣ", "ΟΔΥΣΣΕΥΣ, ΟΔΟΣ", "İstanbul", "I\u0307", "STRASSE ẞ ß",
    "ÀÉÎÕÜ Ñ", "ДОМ Ёж", "Ǆ ǅ ǆ", "ﬁ ﬂ ﬃ", "añ😀b", "👩‍👩‍👧 FAMILY", "e\u0301 E\u0301", "日本語 テキスト", "עברית", "العربية",
    "<a href=\"x\">Tom & 'Jerry'</a>", "&amp; &lt; already", "\"''\"", "`code` ~tilde~ (paren) [x] {y}",
    "?.,!;:'\"()[]{}*~`", "...word...", "'quoted'", "*bold* text*", "snake_case-and/path", "x" * 19, "x" * 20,
    "a b " * 5, "word " * 40, "supercalifragilistic " * 12, "{}[]()<>|\\/@#$%^&*+=~`\"':;,!?.-_" * 2,
    "def f(x):\n    return x + 1\n" * 6, "tab\tseparated\tvalues\t", "nul\x00inside",
]

FLOATS = [
    0.0, -0.0, 0.5, 1.5, 2.5, 3.5, -0.5, -1.5, -2.5, 0.05, 0.15, 0.25, 0.35, 0.45, 0.125, 0.375, 0.625, 0.875,
    0.0625, 0.1875, 2.675, 1.005, 1.115, 0.285, 1e15, 1e16, 1e17, 123456789012345680.0, 9999999999999998.0,
    1e22, 1e23, 5e-324, 2.2250738585072014e-308, 1.7976931348623157e308, 1e-4, 1e-5, 0.00012345, 0.000012345,
    0.1, 0.2, 0.30000000000000004, 1 / 3, 2 / 3, 100.0, 1.0, 12.0, 99.95, 99.995, 0.995, 0.9995, 3.14159265358979,
    1798000000.0, 1798000000.123, -1e-7, 4.35, 4.45, 8.345, 0.0005, 0.0015, 0.0025,
]


def store_texts(limit: int = 90) -> List[str]:
    conn = sqlite3.connect(f"file:{STORE.as_posix()}?mode=ro", uri=True)
    try:
        rows = [r[0] for r in conn.execute("SELECT content FROM genes ORDER BY gene_id") if r[0]]
    finally:
        conn.close()
    odd = [t for t in rows if not t.isascii()]
    step = max(1, len(rows) // limit)
    return list(dict.fromkeys(t[:600] for t in odd + rows[::step]))


def texts() -> List[str]:
    cased = [c for c in EVERY_CHAR if c.lower() != c or len(c.upper()) > 1]
    return list(dict.fromkeys(
        EDGE_TEXT
        + ["".join(cased[i:i + 40]) for i in range(0, len(cased), 40)]
        + [f"{c}left{c}middle{c}{c}right{c}" for c in SPACES]
        + store_texts()))


def numbers() -> List[float]:
    rng = random.Random(7)
    return FLOATS + [rng.uniform(-10, 10) for _ in range(80)] + [
        rng.random() * 10.0 ** rng.randint(-20, 20) for _ in range(80)] + [
        rng.randint(0, 4000) / 16 for _ in range(40)]


def sums() -> List[List[float]]:
    rng = random.Random(11)
    fixed = [[], [0.1] * 10, [1e16, 1.0, -1e16], [1.0, 1e100, 1.0, -1e100], [-0.0], [0.1, 0.2, 0.3], [1e308, 1e308]]
    return fixed + [[rng.uniform(-1, 1) * 10.0 ** rng.randint(-8, 8) for _ in range(rng.randint(2, 40))]
                    for _ in range(80)]


def build() -> Dict[str, List[Any]]:
    if sys.version_info < (3, 12):
        raise SystemExit("needs Python 3.12 or later: sum() is different before it")
    everything = texts()

    def each(f: Callable[[str], Any]) -> List[Any]:
        return [[t, f(t)] for t in everything]

    nums = numbers()
    stream = random.Random(0)
    return {
        "lower": each(str.lower),
        "is_space": [[c, True] for c in SPACES] + [[c, False] for c in "a0_-\u200b\ufeff\u180e\u2060\x00\x1b\x7f"
                                                   + "".join(chr(c) for c in range(0x21, 0x40))],
        "strip": each(str.strip),
        "rstrip": each(str.rstrip),
        "strip_chars": [[t, _STRIP_CHARS, t.strip(_STRIP_CHARS)] for t in everything]
        + [["?. what? ", "?. ", "?. what? ".strip("?. ")]],
        "split_ws": each(str.split),
        "splitlines": each(str.splitlines),
        "splitlines_keep": each(lambda t: t.splitlines(keepends=True)),
        "char_len": each(len),
        "char_prefix": [[t, n, t[:n]] for t in everything for n in (0, 1, 7, 40)],
        "html_escape": each(html.escape),
        "estimate_tokens": each(estimate_tokens),
        "round_to": [[repr(x), d, repr(round(x, d))] for x in nums for d in (0, 1, 2, 3, 4, 6)],
        "fmt_fixed": [[repr(x), d, f"{x:.{d}f}"] for x in nums for d in (0, 1, 2, 3)],
        "repr_f64": [[x.hex(), repr(x)] for x in nums],
        "py_sum": [[[repr(x) for x in xs], repr(float(sum(xs)))] for xs in sums()],
        # [seed, lengths asked in turn, results]
        "choice": [[seed, [n], [r.choice(range(n)) for _ in range(100)]]
                   for n in range(1, 41) for seed in (0,) for r in [random.Random(seed)]]
        + [[0, list(range(1, 41)), [stream.choice(range(1 + i % 40)) for i in range(1000)]]]
        + [[seed, [10], [r.choice(range(10)) for _ in range(50)]]
           for seed in (1, 42, 2**32 - 1, 2**32, 2**40 + 5) for r in [random.Random(seed)]],
    }


def main() -> int:
    vectors = build()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{json.dumps(name)}: [\n" + ",\n".join(json.dumps(v) for v in rows) + "\n]"
             for name, rows in vectors.items()]
    OUT.write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8", newline="\n")
    print({name: len(rows) for name, rows in vectors.items()}, OUT.stat().st_size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
