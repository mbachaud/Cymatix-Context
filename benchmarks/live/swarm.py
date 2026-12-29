"""How does one server hold up when many agents ask it at once, and some of them write?

    python benchmarks/live/swarm.py --rust rust/target/release/cymatix --store BED/NAME.db \\
        --questions questions.json --callers 1,8,32,64 --write-every 10 --out receipt.json

``questions.json`` is a list of texts, or of objects with ``query``; the needle files of
``benchmarks/dogfood`` work as they are. The same requests are sent with each number of callers, in two parts.

**Asking only.** One server on a copy of the store, opened read-only, answers every
question for each number of callers. Nothing changes between the runs, so an answer that
differs from the run with one caller was changed by the load. There should be none.

**Asking and writing.** Each number of callers gets a fresh copy of the store. After every
``--write-every`` questions a short memo is stored and then looked for by the caller who
stored it. The memos share no words with the questions, but a store that grows scores its
texts a little differently, and with more callers a question meets the store at another
moment. So answers that differ from one caller's are counted here for information only.
The run with one caller is made twice: what differs between those two is what a replay of
the same log does not reproduce, and should be nothing.

``--writable`` lets the server of the first part write too, and ``--memos-before N`` with
``--quiet-s S`` stores N memos and waits S seconds before that part is measured: together
they tell what a writable server, memos in the store and memos just written each cost.

Every server answers all questions once before it is measured, so that no run pays for a
cold cache. The copies use the shipped ``cymatix.toml``.

Reported per part and number of callers: the time of a request as the caller saw it and as
the server counted it (Cymatix alone, no model in it), failed requests, and how long a
written memo took to be found.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from benchmarks.live.replay import Event, Result, Run, compare, summary, write_results  # noqa: E402
from scripts.parity.client import shipped_settings, start_rust_server  # noqa: E402

#: Syllables no corpus word is made of, so that a memo is found by its own words only.
_SYLLABLES = ("zu", "qa", "xo", "vy", "ji", "wex", "kuz", "pyq", "zha", "qio")


def marker(number: int) -> str:
    """A word that names memo ``number`` and nothing else."""
    digits = f"{number:05d}"
    return "".join(_SYLLABLES[int(d)] for d in digits) + "zq"


def memo(number: int) -> str:
    word = marker(number)
    return (f"Depot memo {word}. The {word} allowance for bay {number % 97 + 1} was set to "
            f"{(number * 37) % 900 + 100} crates after the {word} review. Ask the {word} desk before changing it.\n")


def questions_of(path: Path) -> List[str]:
    rows = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(rows, dict):  # the needle files: {"needles": [...]}
        rows = rows["needles"]
    return [row if isinstance(row, str) else row["query"] for row in rows]


def build_log(questions: List[str], callers: int, write_every: int = 0, endpoint: str = "/context",
              party: Optional[str] = None, extra: Optional[Dict[str, Any]] = None) -> List[Event]:
    """The same requests for every number of callers, dealt out in turn. A memo and the
    request that looks for it go to one caller."""
    who = {"party_id": party} if party else {}
    units: List[List[Event]] = []
    for index, query in enumerate(questions):
        body = {"query": query, "ignore_delivered": True, **who, **(extra or {})}
        units.append([{"id": f"q{index}", "path": endpoint, "body": body}])
        if write_every and (index + 1) % write_every == 0:
            number = (index + 1) // write_every
            units.append([
                {"id": f"w{number}", "path": "/ingest",
                 "body": {"content": memo(number), "content_type": "text", **who,
                          "metadata": {"path": f"memos/{marker(number)}.md"}}},
                {"id": f"p{number}", "path": endpoint, "wants": f"w{number}",
                 "body": {"query": f"{marker(number)} allowance", "ignore_delivered": True, **who}},
            ])
    log: List[Event] = []
    for turn, unit in enumerate(units):
        log.extend({**event, "caller": f"agent-{turn % callers}"} for event in unit)
    return log


def copy_store(store: Path, folder: Path) -> Path:
    """The store and what lies beside it under its name (indexes, logs)."""
    folder.mkdir(parents=True)
    for part in store.parent.glob(store.name + "*"):
        (shutil.copytree if part.is_dir() else shutil.copy2)(part, folder / part.name)
    return folder / store.name


def warm_up(url: str, questions: List[str], endpoint: str, party: Optional[str]) -> None:
    """Every question once, changing nothing in the store."""
    log = build_log(questions, 8, 0, endpoint, party, {"read_only": True})
    Run(url).swarm([{**event, "id": "warm-" + event["id"]} for event in log])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rust", type=Path, required=True)
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--callers", default="1,8,32,64", help="numbers of callers, with commas; 1 is always run")
    parser.add_argument("--write-every", type=int, default=10,
                        help="questions between two memos; 0 leaves out the part that writes")
    parser.add_argument("--limit", type=int, help="only the first so many questions")
    parser.add_argument("--endpoint", default="/context", choices=["/context", "/context/packet"])
    parser.add_argument("--party", help="party_id of every request")
    parser.add_argument("--learn", action="store_true", help="with [retrieval] learn_from_questions = true")
    parser.add_argument("--test-now", help="CYMATIX_TEST_NOW for the servers: a fixed clock, which also "
                                           "keeps the server from renewing its indexes after writes")
    parser.add_argument("--writable", action="store_true",
                        help="the server of the asking-only part may write, as the others may")
    parser.add_argument("--memos-before", type=int, default=0,
                        help="store so many memos before the asking-only part is measured (needs --writable)")
    parser.add_argument("--quiet-s", type=float, default=0.0,
                        help="wait so long after those memos, for the server to renew its indexes")
    parser.add_argument("--findable-timeout", type=float, default=120.0)
    parser.add_argument("--work", type=Path, help="keep the copies, logs and answers here")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    questions = questions_of(args.questions)[: args.limit]
    counts = sorted({1, *(int(n) for n in args.callers.split(","))})
    settings = shipped_settings(args.learn)
    env = {"CYMATIX_TEST_NOW": args.test_now} if args.test_now else {}
    rust = args.rust.resolve()
    found: Dict[str, Any] = {
        "store": str(args.store), "questions": len(questions), "endpoint": args.endpoint,
        "write_every": args.write_every, "learn_from_questions": args.learn, "test_now": args.test_now,
        "asking_only_server": {"writable": args.writable, "memos_before": args.memos_before, "quiet_s": args.quiet_s},
        "asking_only": {}, "asking_and_writing": {},
    }

    def serve(folder: Path, read_only: bool):
        copy = copy_store(args.store, folder)
        config = folder / "cymatix.toml"
        config.write_text(settings, encoding="utf-8")
        return start_rust_server(rust, copy, config, env, log=folder / "server.log", read_only=read_only)

    def measure(url: str, part: str, name: str, callers: int, write_every: int, keep: Path) -> List[Result]:
        replay = Run(url, findable_timeout=args.findable_timeout)
        replay.swarm(build_log(questions, callers, write_every, args.endpoint, args.party))
        write_results(keep / f"answers-{name}.jsonl", replay.results)
        found[part][name] = {"callers": callers, **summary(replay.results, replay.seconds)}
        print(f"{part} {name}: {json.dumps(found[part][name])}", file=sys.stderr, flush=True)
        return replay.results

    with tempfile.TemporaryDirectory() as scratch:
        work = args.work or Path(scratch)
        with serve(work / "asking-only", not args.writable) as server:
            warm_up(server.url, questions, args.endpoint, args.party)
            if args.memos_before:
                first = Run(server.url)
                first.in_order(e for e in build_log([""] * args.memos_before, 1, 1, party=args.party)
                               if e["path"] == "/ingest")
                if any(r["status"] != 200 for r in first.results):
                    raise SystemExit(f"the memos were not stored: {first.results[-1]}")
                time.sleep(args.quiet_s)
            alone = None
            for callers in counts:
                answers = measure(server.url, "asking_only", str(callers), callers, 0, work / "asking-only")
                if alone is None:
                    alone = answers
                else:
                    found["asking_only"][str(callers)]["against_one_caller"] = compare(alone, answers)
        alone = None
        for name, callers in ([("1", 1), ("1-again", 1), *((str(n), n) for n in counts[1:])] if args.write_every else []):
            folder = work / f"writing-{name}"
            with serve(folder, False) as server:
                warm_up(server.url, questions, args.endpoint, args.party)
                answers = measure(server.url, "asking_and_writing", name, callers, args.write_every, folder)
            if alone is None:
                alone = answers
            elif name == "1-again":
                found["same_log_again"] = compare(alone, answers)
            else:
                found["asking_and_writing"][name]["against_one_caller"] = compare(alone, answers)
            if not args.work:
                shutil.rmtree(folder, ignore_errors=True)
    text = json.dumps(found, indent=1)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
