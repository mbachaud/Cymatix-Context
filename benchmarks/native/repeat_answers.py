"""Does the same question get the same answer when a store is asked again and again?

    python benchmarks/native/repeat_answers.py --rust rust/target/release/cymatix \\
        --store STORE.db --questions questions.json --out receipt.json

``questions.json`` is a list of texts. Every arm works on its own copy of the store, with
the shipped ``cymatix.toml``. A round asks all questions at ``/context`` and then all at
``/context/packet``; each round is compared with the first. Nothing is left out as already
sent, so whatever changes comes from the store.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from scripts.parity.client import request, shipped_settings, start_rust_server  # noqa: E402

#: Name -> the setting, and what is added to each request.
ARMS: Dict[str, Tuple[bool, Dict[str, Any]]] = {
    "learning": (True, {}),
    "not_learning": (False, {}),
    "learning_read_only_requests": (True, {"read_only": True}),
}

Seen = Tuple[str, List[str]]


def _context(body: Any) -> Seen:
    answer = body[0]
    return answer["content"], [c["gene_id"] for c in answer["agent"]["citations"]]


def _packet(body: Any) -> Seen:
    items = [i["gene_id"] for part in ("verified", "stale_risk") for i in body.get(part) or []]
    return "", items


def ask_rounds(url: str, questions: List[str], extra: Dict[str, Any], rounds: int) -> Dict[str, List[List[Seen]]]:
    seen: Dict[str, List[List[Seen]]] = {"/context": [], "/context/packet": []}
    for _ in range(rounds):
        for path, read in (("/context", _context), ("/context/packet", _packet)):
            answers = []
            for query in questions:
                answer = request(url + path, {"query": query, "ignore_delivered": True, **extra})
                if answer["status"] != 200:
                    raise SystemExit(f"{path}: {answer}")
                answers.append(read(answer["body"]))
            seen[path].append(answers)
    return seen


def changes(first: List[Seen], later: List[Seen]) -> Dict[str, int]:
    pairs = list(zip(first, later))
    return {
        "text": sum(a[0] != b[0] for a, b in pairs),
        "order": sum(a[1] != b[1] for a, b in pairs),
        "documents": sum(set(a[1]) != set(b[1]) for a, b in pairs),
        "first_document": sum(a[1][:1] != b[1][:1] for a, b in pairs),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rust", type=Path, required=True)
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    questions = json.loads(args.questions.read_text(encoding="utf-8"))
    found: Dict[str, Any] = {"questions": len(questions), "rounds": args.rounds, "changed_since_the_first_round": {}}
    with tempfile.TemporaryDirectory() as work:
        for name, (learns, extra) in ARMS.items():
            folder = Path(work) / name
            folder.mkdir()
            for part in args.store.parent.glob(args.store.name + "*"):
                (shutil.copytree if part.is_dir() else shutil.copy2)(part, folder / part.name)
            config = folder / "cymatix.toml"
            config.write_text(shipped_settings(learns), encoding="utf-8")
            with start_rust_server(args.rust.resolve(), folder / args.store.name, config, {}, log=folder / "log",
                                   read_only=False) as server:
                seen = ask_rounds(server.url, questions, extra, args.rounds)
            found["changed_since_the_first_round"][name] = {
                path: [changes(rounds[0], later) for later in rounds[1:]] for path, rounds in seen.items()}
    text = json.dumps(found, indent=1)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
