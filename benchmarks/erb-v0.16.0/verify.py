"""Checks this folder, and what reproduce.py has made so far, against the frozen run in frozen.json. No model is called.

    python verify.py            uses the same environment settings as reproduce.py; without ERB_ROOT it checks this folder alone

1. Every file here is the frozen one.                2. The cymatix program is v0.16.0 with the settings of the run.
3. The first search of all 500 questions gives the same documents and the same text (needs the steps build and packets)."""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
F = json.loads((HERE / "frozen.json").read_text(encoding="utf-8"))
SELF = {"frozen.json", "README.md"}
NAME_ONLY = {"session.default_party_id"}        # who asks: our run had "parity-caller". No document in the store has an owner, so it changes nothing
bad = 0


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_digest(path):
    """Line ends do not count: git may change them."""
    return digest(path.read_bytes().replace(b"\r\n", b"\n"))


def say(ok, text):
    global bad
    bad += not ok
    print("ok      " if ok else "DIFFERS ", text)


def packet_digest(text):
    """The text of a packet without the line above each document: that line holds a score that depends on the date."""
    return digest(re.sub(r"^\[gene=.*$", "", text, flags=re.M).encode("utf-8"))


def files_of(text):
    return re.findall(r'^<GENE src="([^"]*)"', text, re.M)


def flat(d, at=""):
    return {k: v for a, b in d.items() for k, v in (flat(b, f"{at}{a}.") if isinstance(b, dict) and b else {f"{at}{a}": b}).items()}


def main():
    for name, want in F["files"].items():
        say((HERE / name).exists() and file_digest(HERE / name) == want, name)
    if "ERB_ROOT" not in os.environ:
        return
    import reproduce as r
    if not r.STORE.exists():
        return print("no store yet: run  python reproduce.py build")
    with r.server() as url:
        d = json.loads(r.urllib.request.urlopen(url + "/admin/config-dump", timeout=60).read())
    say((d["engine"]["version"], d["engine"]["commit"]) == (F["cymatix"]["version"], F["cymatix"]["commit"]), f"program {d['engine']['version']} {d['engine']['commit'][:8]}")
    say(d["genome"]["total_genes"] == F["store"]["pieces"], f"pieces in the store: {d['genome']['total_genes']}, in the run {F['store']['pieces']}")
    want, have = (flat(x) for x in (json.loads((HERE / "runtime-settings.json").read_text(encoding="utf-8")), d["config"]))
    other = sorted(k for k in want.keys() | have.keys() if want.get(k) != have.get(k) and want.get(k) != "<path>" and k not in NAME_ONLY)
    say(not other, f"{len(want)} settings in force" + (": " + ", ".join(other) if other else ""))
    got, frozen = {x["id"]: x["text"] for x in r.read(r.WORK / "packets.jsonl")}, r.read(HERE / "packets-frozen.jsonl")
    if len(got) < 500:
        return print("no 500 first searches yet: run  python reproduce.py packets")
    say(all(files_of(got[x["id"]]) == x["files"] for x in frozen), f"same documents in the same order: {sum(files_of(got[x['id']]) == x['files'] for x in frozen)} of 500 first searches")
    say(all(packet_digest(got[x["id"]]) == x["sha256"] for x in frozen), f"same text: {sum(packet_digest(got[x['id']]) == x['sha256'] for x in frozen)} of 500 first searches")


if __name__ == "__main__":
    main()
    print("everything checked is as frozen" if not bad else f"{bad} checks differ")
    sys.exit(bool(bad))
