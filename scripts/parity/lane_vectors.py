"""What Python says to sets of lanes, right and wrong ones, for the Rust launcher.

    python scripts/parity/lane_vectors.py    # writes rust/cymatix/tests/data/lane_vectors.json

``tests/test_rust_lanes.py`` fails when the file is out of date. A folder is
written as ``BASE`` and with ``/``, as it differs per computer.
"""
from __future__ import annotations

import dataclasses
import json
import sys
import tempfile
from pathlib import Path
from typing import List

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cymatix_context.config import LaneConfig
from cymatix_context.lanes import LaneConfigError, lane_command, lane_env, validate_lanes

REPO = Path(__file__).resolve().parents[2]
OUT = REPO / "rust" / "cymatix" / "tests" / "data" / "lane_vectors.json"


def lane(name: str = "staging", port: int = 11999, genome_path: str = "", **more) -> LaneConfig:
    return LaneConfig(name=name, port=port, genome_path=genome_path or f"g/{name.strip('./') or 'none'}/x.db", **more)


STABLE = lane("stable", 11437)
CASES: List[List[LaneConfig]] = [
    [STABLE],
    [STABLE, lane(), lane("eval2", 12000, role="x", autostart=False)],
    *[[STABLE, lane(name)] for name in ("", "has space", "../escape", "UPPER", "a" * 32, "a" * 33, "-a", "a-_9", "it's", 'say "hi"', "back\\slash", "\u00fcber")],
    [STABLE, lane("stable", 12000, "g/other/x.db")],
    [lane("other", 12000), STABLE],
    [STABLE, lane(), lane("staging", 12000, "g/b/x.db")],
    *[[STABLE, lane(port=port)] for port in (11438, 11440, 8787, 11437)],
    [STABLE, lane(), lane("b", 11999)],
    [STABLE, lane(genome_path="g/stable/other.db")],
    [STABLE, lane(genome_path="./g/../g/stable/other.db")],
    [STABLE, lane(program="cymatix-rs")],
    [STABLE, lane(program="cymatix-rs", config_path="own.toml")],
    [STABLE, lane(program="cymatix-rs", python_executable="python")],
    [STABLE, lane(program="cymatix-rs", engine_path="tree")],
    [lane("stable", 11437, program="cymatix-rs")],
    [STABLE, lane(engine_path="tree", config_path="own.toml")],
    *[[STABLE, lane(genome_source=source)] for source in ("snapshot:stable", "snapshot:", "snapshot", "copy:stable", "snapshot:staging", "snapshot:nope", "snapshot:a:b")],
    [STABLE, lane("Bad Name", 11437, "g/stable/y.db", program="p", engine_path="e", genome_source="x")],
]


def vectors() -> list:
    out = []
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp).resolve()

        def shown(text: str) -> str:
            # A message holds paths as they are, other text escaped: only paths begin with the folder.
            before, *rest = text.split(str(base))
            return before + "".join("BASE" + part.split(" ", 1)[0].replace("\\", "/") + part[len(part.split(" ", 1)[0]):] for part in rest)

        for lanes in CASES:
            try:
                validate_lanes(lanes, base_dir=base)
                error = None
            except LaneConfigError as exc:
                error = shown(str(exc))
            row = {"lanes": [dataclasses.asdict(one) for one in lanes], "error": error}
            if error is None:
                last = lanes[-1]
                env = {k: shown(v) for k, v in lane_env(last, base_dir=base).items() if k != "PYTHONPATH"}
                command = lane_command(last, "127.0.0.1", base_dir=base)
                row["env"], row["command"] = env, command and [shown(part) for part in command]
            out.append(row)
    return out


def text() -> str:
    return "[\n" + ",\n".join(json.dumps(row) for row in vectors()) + "\n]\n"


if __name__ == "__main__":
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text(), encoding="utf-8", newline="\n")
    print(OUT)
