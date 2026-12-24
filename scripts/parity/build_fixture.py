"""Build the stores and questions two engines are compared on.

    python scripts/parity/build_fixture.py            # writes tests/parity/

Everything is a literal or comes from a seeded generator, and the clock is
frozen, so a rebuild gives the same rows. The results are committed because
the Rust checks have to outlive this script. After a change here, rebuild and
record the goldens again (scripts/parity/goldens.py).

Two stores, because one document owned by another party switches the whole
store to the filtered tag path:

    store.db          about 300 documents, nobody owns any
    store-parties.db  about 40 documents, some owned by two parties
"""
from __future__ import annotations

import json
import os
import random
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlencode

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

NOW = 1798000000.0
OUT = REPO / "tests" / "parity"
DAY = 86400.0
#: No machine has this folder: freshness checks look for the file on disk.
SRC = "/parity-fixture"
CALLER = "parity-caller"

#: What every engine run compared against the goldens has to set.
ENV = {
    "CYMATIX_TEST_NOW": str(int(NOW)),
    "CYMATIX_MATH": "loops",
    "CYMATIX_PARTY_ID": CALLER,
    "CYMATIX_STAGE_DUMP": "1",
    "CYMATIX_DISABLE_LEARN": "1",
    "CYMATIX_COVER_INDEX_AUTOBUILD": "0",
    "PYTHONHASHSEED": "0",
    "PYTHONUTF8": "1",
}

TOPICS: Dict[str, List[str]] = {
    "cache": "eviction policy ttl invalidation redis entry memory warm miss ratio key shard".split(),
    "auth": "login token session jwt cookie expiry password signin role scope header refresh".split(),
    "database": "sqlite index query schema migration vacuum page transaction lock row table join".split(),
    "network": "socket timeout retry proxy port packet latency dns gateway tls stream buffer".split(),
    "billing": "invoice total payment refund tax currency ledger customer receipt charge plan credit".split(),
    "compiler": "parser token syntax tree optimizer register branch inline pass symbol linker loop".split(),
    "garden": "soil tomato water seed prune compost harvest frost root sunlight bed mulch".split(),
    "orbit": "satellite launch burn altitude fuel stage telemetry window apogee drift antenna payload".split(),
}
VERBS = "updates checks stores drops builds reads sends keeps moves counts".split()


@dataclass
class Doc:
    kind: str
    content: str
    source: Optional[str] = None
    domains: List[str] = field(default_factory=list)
    entities: List[str] = field(default_factory=list)
    key_values: List[str] = field(default_factory=list)
    created_at: float = NOW - 400 * DAY
    decay: float = 1.0
    chromatin: int = 0
    co_activated: List[str] = field(default_factory=list)
    recent: List[float] = field(default_factory=list)
    sequence_index: Optional[int] = None
    verified_at: Optional[float] = NOW - 10 * DAY
    supersedes: Optional[str] = None
    party: Optional[str] = None
    #: raw column values written over the row after it is stored
    raw: Dict[str, Optional[str]] = field(default_factory=dict)

    @property
    def gene_id(self) -> str:
        from cymatix_context.knowledge_store import KnowledgeStore

        return KnowledgeStore.make_gene_id(self.content)


def _sentence(rng: random.Random, topic: str) -> str:
    words = TOPICS[topic]
    a, b, c = rng.sample(words, 3)
    return f"The {topic} {a} {rng.choice(VERBS)} the {b} before each {c}."


def _general(rng: random.Random) -> List[Doc]:
    docs = []
    for topic, words in TOPICS.items():
        for n in range(26):
            tags = rng.sample(words, 4)
            docs.append(Doc(
                "general",
                f"# {topic} note {n}\n\n" + "\n".join(
                    " ".join(_sentence(rng, topic) for _ in range(rng.randint(1, 4)))
                    for _ in range(rng.randint(1, 7))),
                source=f"{SRC}/{topic}/{tags[0]}_{n}.md",
                domains=[topic, *tags[:2]],
                entities=tags,
                key_values=[f"{tags[0]}={rng.randint(1, 900)}"] if n % 3 == 0 else [],
                decay=round(rng.uniform(0.2, 1.0), 3),
                sequence_index=n if n % 2 else None,
                created_at=NOW - rng.uniform(3, 900) * DAY,
                # Every other note was verified within two hours, so packets have
                # fresh items and the confidence formula decides, not staleness.
                verified_at=NOW - (rng.uniform(60, 7200) if n % 2 else rng.uniform(0.1, 60) * DAY),
            ))
    return docs


CODE = {
    "py": "def evict_oldest(cache, limit):\n    \"\"\"Drop the oldest entries.\"\"\"\n"
          "    while len(cache) > limit:\n        cache.popitem(last=False)\n    return cache\n",
    "rs": "pub fn evict_oldest(cache: &mut Vec<u64>, limit: usize) {\n"
          "    while cache.len() > limit {\n        cache.remove(0);\n    }\n}\n",
    "ts": "export function evictOldest<T>(cache: Map<string, T>, limit: number): void {\n"
          "  for (const key of cache.keys()) {\n    if (cache.size <= limit) break;\n"
          "    cache.delete(key);\n  }\n}\n",
    "md": "## Evicting the oldest entry\n\n1. Read the limit.\n2. Drop entries from the front.\n\n"
          "| limit | result |\n|---|---|\n| 10 | 10 newest |\n",
}


def main_documents() -> List[Doc]:
    rng = random.Random(20261223)
    docs = _general(rng)

    # Unicode: case mapping, digits, combining marks, characters against bytes.
    docs += [
        Doc("unicode", "Die Straße und die STRASSE treffen sich in İstanbul; the ﬁle was found.",
            f"{SRC}/straße/İstanbul_ﬁle.md", ["straße", "istanbul"], ["straße", "İstanbul", "ﬁle"]),
        Doc("unicode", "Temperature ٣٤ degrees, naïve café résumé, Ωmega ohm Å ångström.",
            f"{SRC}/unicode/ångström-٣٤.md", ["temperature", "café"], ["ångström", "résumé"]),
        Doc("unicode", "Emoji launch 🚀🚀 note: 👩‍👩‍👧 family, e\u0301 against é, and a\u00a0hard space. " * 60,
            f"{SRC}/emoji/rocket_🚀.md", ["emoji", "launch"], ["rocket", "family"]),
        Doc("unicode", "日本語の文書です。キャッシュの説明。cache eviction 日本語 " * 40,
            f"{SRC}/日本語/キャッシュ.md", ["日本語", "cache"], ["キャッシュ"]),
    ]

    # Rows whose stored JSON is not what the models write.
    odd = dict(domains=["oddjson", "record"], entities=["oddjson"])
    docs += [
        Doc("odd-json", "oddjson escaped record about quoting", f"{SRC}/odd/escaped.md", **odd,
            raw={"promoter": '{"domains":["odd\\u006ason","quo\\"te"],"entities":["oddjson"],"intent":"","summary":""}'}),
        Doc("odd-json", "oddjson spaced record about whitespace", f"{SRC}/odd/spaced.md", **odd,
            raw={"promoter": '{ "entities": ["oddjson"], "domains": [ "oddjson" , "record" ] }',
                 "epigenetics": '{ "decay_score": 0.5, "created_at": 1797990000.0 }'}),
        Doc("odd-json", "oddjson null record about missing metadata", f"{SRC}/odd/null.md", **odd,
            raw={"promoter": None, "epigenetics": None, "key_values": None, "codons": None}),
        Doc("odd-json", "oddjson corrupt record about broken metadata", f"{SRC}/odd/corrupt.md", **odd,
            raw={"promoter": '{"domains":["oddjson"', "epigenetics": "not json"}),
        Doc("odd-json", "oddjson empty record about blank metadata", f"{SRC}/odd/empty.md", **odd,
            raw={"promoter": "{}", "epigenetics": "{}"}),
        Doc("odd-json", "oddjson number record with integer created_at", f"{SRC}/odd/integer.md", **odd,
            raw={"epigenetics": '{"created_at":1797990000,"decay_score":1}'}),
    ]

    # Ties: same words, tags and metadata, so only the id can order them.
    for group in range(5):
        for n in range(4):
            docs.append(Doc(
                "tie", f"tiegroup{group} identical twin statement\nvariant {'abcd'[n]}",
                f"{SRC}/tie/twins.md", [f"tiegroup{group}"], [f"tiegroup{group}", "identical"]))

    # Lifecycle: cold, middle and superseded documents.
    old = Doc("superseded", "retention period for lifecycle logs is thirty days", f"{SRC}/life/old.md",
              ["lifecycle", "retention"], ["retention", "period"])
    docs += [
        old,
        Doc("lifecycle", "lifecycle policy: the retention window for logs is now ninety days",
            f"{SRC}/life/new.md", ["lifecycle"], ["ninety"], supersedes=old.gene_id),
        Doc("cold", "lifecycle archive entry that is cold", f"{SRC}/life/cold.md",
            ["lifecycle", "archive"], ["archive"], chromatin=2),
        Doc("lifecycle", "lifecycle archive entry in the middle state", f"{SRC}/life/middle.md",
            ["lifecycle", "archive"], ["archive"], chromatin=1),
        Doc("lifecycle", "lifecycle page kept on the web", "https://parity-fixture.invalid/life/page",
            ["lifecycle", "web"], ["page"]),
        Doc("lifecycle", "lifecycle note without a source", None, ["lifecycle"], ["note"]),
        Doc("lifecycle", "lifecycle note never verified", f"{SRC}/life/unverified.md",
            ["lifecycle"], ["never"], verified_at=None, created_at=NOW - 2000 * DAY),
        # Asked for on /context only. A packet's title is PurePath(source).name, which
        # splits this path on Windows but not on Linux or macOS.
        Doc("windows-path", "backslashes separate these folders", "C:\\parity-fixture\\drive\\winonly.md",
            ["winpath"], ["backslashes"]),
    ]

    # A chain for the random walk, with a dead end, a dangling id and a loop.
    chain = [Doc("chain", f"walkchain link {n} describes the resonance path step {n}", f"{SRC}/chain/link_{n}.md",
                 ["walkchain", "resonance"], ["walkchain", f"link{n}"]) for n in range(9)]
    ids = [d.gene_id for d in chain]
    chain[0].co_activated = [ids[3], ids[1], ids[2]]
    chain[1].co_activated = [ids[0], ids[4]]
    chain[2].co_activated = [ids[5], ids[5], ids[6], "0000000000000000"]
    chain[3].co_activated = [ids[0]]
    chain[4].co_activated = [ids[7], ids[8], ids[1]]
    docs += chain

    # Authority: path and domain hits, inside and outside the 48-hour window.
    docs += [
        Doc("recent", "Beacon summary written an hour ago", f"{SRC}/beacon/BEACON_NOTES.md",
            ["beacon"], ["summary"], created_at=NOW - 3600),
        Doc("recent", "Beacon summary written forty seven hours ago", f"{SRC}/misc/a.md",
            ["beacon"], ["summary"], created_at=NOW - 47 * 3600),
        Doc("recent", "Beacon summary written forty nine hours ago", f"{SRC}/misc/b.md",
            ["beacon"], ["summary"], created_at=NOW - 49 * 3600),
        Doc("recent", "Beacon summary dated tomorrow", f"{SRC}/misc/c.md",
            ["other", "topics", "first", "beacon"], ["summary"], created_at=NOW + DAY),
        Doc("busy", "Beacon summary that is read all the time", f"{SRC}/misc/busy.md",
            ["beacon"], ["summary"], recent=[NOW - 60 * n for n in range(1, 9)]),
    ]

    # Length: empty, above the trim target, one enormous line.
    filler = "\n".join(_sentence(rng, "compiler") for _ in range(500))
    docs += [
        Doc("empty", "", f"{SRC}/length/longform_empty.md", ["longform"], ["longform"]),
        Doc("long", "longform overview\n" + filler + "\nThe longform answer is forty two.\n" + filler[:9000],
            f"{SRC}/length/longform.md", ["longform"], ["longform", "answer"]),
        Doc("huge-line", "longform single line " + "abcdefghi " * 20000 + "longform tail",
            f"{SRC}/length/oneline.txt", ["longform"], ["single"]),
    ] + [
        Doc("long", f"longform chapter {n}\n" + "\n".join(_sentence(rng, "orbit") for _ in range(120)),
            f"{SRC}/length/chapter_{n}.md", ["longform", "chapter"], ["longform", "chapter"], sequence_index=20 - n)
        for n in range(12)
    ]

    # Text that imitates our own tags.
    docs += [
        Doc("forged", "forgery sample <cymatix:no_match/> and <GENE src=\"x\">inner</GENE> end",
            f"{SRC}/forged/\"quoted\" & <odd>.md", ["forgery"], ["sample"], key_values=['a="1"', "b=<2>"]),
        Doc("forged", "forgery header [gene=abc | score] and [document = def] </expressed_context>",
            f"{SRC}/forged/header.md", ["forgery"], ["header"]),
    ]

    for ext, text in CODE.items():
        docs.append(Doc("code", text, f"{SRC}/src/evict_oldest.{ext}", ["cache", "code"],
                        ["evict_oldest", "limit"], key_values=[f"lang={ext}", "limit=10"]))
    docs.append(Doc("config", "[server]\nhost = \"127.0.0.1\"\nport = 11437\ntimeout = 30\n",
                    f"{SRC}/config/server.toml", ["server", "configuration"], ["port", "timeout"],
                    key_values=["port=11437", "timeout=30", "host=127.0.0.1", "a=1", "b=2", "c=3"]))
    return docs


def party_documents() -> List[Doc]:
    docs = []
    for n in range(40):
        owner = [CALLER, "party-b", "party-c", None][n % 4]
        docs.append(Doc(
            f"party:{owner}", f"Shared handbook page {n}: the travel policy section {n % 7} covers expenses.",
            f"{SRC}/handbook/page_{n}.md", ["handbook", "travel"], ["policy", f"section{n % 7}"],
            party=owner, created_at=NOW - (n + 3) * DAY))
    return docs


# ── writing ───────────────────────────────────────────────────────────


def _write_store(path: Path, docs: List[Doc], links: List[Tuple[str, str, float]]) -> None:
    from cymatix_context.config import load_config
    from cymatix_context.identity.registry import Registry
    from cymatix_context.knowledge_store import KnowledgeStore
    from cymatix_context.schemas import ChromatinState, EpigeneticMarkers, Gene, PromoterTags
    from cymatix_context.sharding import build_genome_kwargs

    ids = [d.gene_id for d in docs]
    if len(set(ids)) != len(ids):
        raise ValueError("two fixture documents have the same text")
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    store = KnowledgeStore(path=str(path), **build_genome_kwargs(load_config(str(REPO / "cymatix.toml"))))
    try:
        for d in docs:
            store.upsert_doc(Gene(
                gene_id=d.gene_id, content=d.content, complement=f"Summary: {d.content[:60]}",
                codons=["part one", "part two"],
                promoter=PromoterTags(domains=d.domains, entities=d.entities, intent="reference",
                                      summary=d.content[:80], sequence_index=d.sequence_index),
                epigenetics=EpigeneticMarkers(
                    created_at=d.created_at, last_accessed=d.created_at, decay_score=d.decay,
                    recent_accesses=d.recent),
                chromatin=ChromatinState(d.chromatin), source_id=d.source, key_values=d.key_values,
                last_verified_at=d.verified_at, supersedes=d.supersedes,
            ), apply_gate=False)
        if any(d.party for d in docs):
            registry = Registry(store)
            for d in docs:
                if d.party:
                    registry.attribute_gene(d.gene_id, party_id=d.party, authored_at=d.created_at)
        if links:
            store.store_harmonic_weights(links)
        with store._write_lock:
            for d in docs:
                # Storing links documents to each other; the fixture's own links win.
                epi = json.loads(store.conn.execute(
                    "SELECT epigenetics FROM genes WHERE gene_id = ?", (d.gene_id,)).fetchone()[0])
                epi["co_activated_with"] = d.co_activated
                values = {"epigenetics": json.dumps(epi, separators=(",", ":")), **d.raw}
                if d.verified_at is None:
                    values["last_verified_at"] = None
                store.conn.execute(
                    f"UPDATE genes SET {', '.join(f'{c} = ?' for c in values)} WHERE gene_id = ?",
                    (*values.values(), d.gene_id))
            store.conn.commit()
    finally:
        store.close()
    # One plain file: no WAL beside it, nothing left over from the writes.
    conn = sqlite3.connect(path)
    try:
        conn.execute("DELETE FROM health_log")
        # The identity tables stamp their own rows with the real time.
        for table in ("orgs", "parties"):
            conn.execute(f"UPDATE {table} SET created_at = ?", (NOW,))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("VACUUM")
    finally:
        conn.close()


def _links(docs: List[Doc]) -> List[Tuple[str, str, float]]:
    chain = [d.gene_id for d in docs if d.kind == "chain"]
    ties = [d.gene_id for d in docs if d.kind == "tie"][:4]
    cache = [d.gene_id for d in docs if d.kind == "general" and d.domains[0] == "cache"][:6]
    return (
        [(a, b, 0.5) for a, b in zip(chain, chain[1:])]
        + [(chain[0], other, 0.9) for other in chain[2:7]]
        + [(ties[0], ties[1], 0.4)]
        + [(cache[0], other, 0.7) for other in cache[1:]]
    )


# ── questions ─────────────────────────────────────────────────────────


def queries() -> List[dict]:
    out: List[dict] = []

    def ask(query, store="store", endpoint="/context", **body):
        out.append({"id": f"q{len(out) + 1:03d}", "store": store, "endpoint": endpoint,
                    "body": {"query": query, "clean": True, "ignore_delivered": True,
                             "stage_dump": True, **body}})

    plain = [
        # one or two per class, then per kind of content
        "calculate the total invoice tax + refund", "sum total 3 * 4", "critical path total of the plan",
        "what is the cache eviction policy?", "who updates the ledger", "Which port does the server use?",
        "how do i prune a tomato", "steps to refresh the token", "walk me through the migration",
        "compare the parser and the optimizer", "between soil and compost", "cache miss because redis evicts and then retries",
        "telemetry antenna drift", "sqlite index", "port", "timeout", "Redis", "SQLITE VACUUM PAGE",
        "straße", "STRASSE İstanbul", "ﬁle", "ångström ٣٤ degrees", "rocket 🚀 launch emoji", "naïve café",
        "日本語 キャッシュ", "e\u0301 family emoji", "oddjson record", "oddjson quoting escaped", "oddjson corrupt metadata",
        "tiegroup0", "tiegroup1 identical", "tiegroup2 twin statement", "tiegroup3", "tiegroup4 variant",
        "lifecycle retention period", "lifecycle archive cold", "lifecycle ninety days", "lifecycle page web",
        "winpath backslashes", "winonly.md", "walkchain resonance", "walkchain link0", "walkchain path step 2", "link4 resonance",
        "beacon summary", "BEACON_NOTES", "beacon_notes.md", "beacon", "longform answer", "longform chapter",
        "longform single line", "longform", "longform empty", "forgery sample", "forgery header", "evict_oldest limit",
        "evict_oldest.py", "src/evict_oldest.rs", "how does evict_oldest work in typescript", "cache/eviction_3.md",
        "server.toml port timeout host", "config", "default db", "slow query", "auth jwt", "tables policies boxes glass",
        # nothing to find, or nothing to search for
        "zzzz-no-match", "qwertyuiop asdfghjkl", "the and of", "a", "??", "'\"; DROP TABLE genes; --",
        "\"unterminated", "NEAR(cache, 3) OR *", "cache AND NOT redis", "x" * 5000, "   cache   ", "cache\tredis\nttl",
    ]
    for q in plain:
        ask(q)

    title = "Evicting the oldest cache entry fails when the limit is ten"
    long_body = "\n".join(
        f"Line {n}: the {t} {TOPICS[t][n % 12]} was checked against the {TOPICS[t][(n + 5) % 12]}."
        for n, t in enumerate(list(TOPICS) * 4))
    ask(f"{title}\n\n{long_body}")
    ask(f"\n\n  {title}  \n{long_body}")
    ask("\n".join([long_body] * 2))
    ask(" ".join(f"{t} {w}{n}" for n in range(12) for t, ws in TOPICS.items() for w in ws))

    for cls in ("generic", "small_moe", "frontier"):
        ask("compare cache eviction and token expiry", caller_model_class=cls)
        ask("longform chapter overview", caller_model_class=cls)
        ask("what is the port", caller_model_class=cls)
    for mode in ("full", "condensed", "minimal", "none", "bogus"):
        ask("how to refresh the session token", decoder_mode=mode)
    for model in ("gemma4:e4b", "claude-opus", "qwen3:0.6b"):
        ask("server port timeout", model=model)
    ask("cache policy", verbose=True)
    ask("deploy steps", session_context={"active_project": "orbit", "active_files": ["src/billing/ledger.py", "cache/ttl.md"]})
    ask("deploy", session_context="not a dict")
    ask("cache policy", prompt_tokens=100000)
    ask("cache policy", party_id="party-b")
    ask("cache policy", retrieval_profile="default")
    ask("cache policy", include_cold=True, query_type="semantic")

    for q in ("cache eviction policy", "oddjson record", "lifecycle retention period", "lifecycle note",
              "zzzz-no-match", "at", "longform answer", "tiegroup0", "straße", "beacon"):
        ask(q, endpoint="/context/packet")
    for n in (1, 8, 32, 0, 99, "4", "many", None):
        ask("token session login", endpoint="/context/packet", max_genes=n)
    for task in ("explain", "plan", "edit", "debug", "quote", "nonsense"):
        ask("lifecycle retention window", endpoint="/context/packet", task_type=task)
    ask("longform answer", endpoint="/context/packet", include_raw=True)
    ask("longform answer", endpoint="/context/packet", max_item_chars=50)
    ask("rocket family emoji", endpoint="/context/packet", max_item_chars=31)
    ask("lifecycle note", response_mode="packet")
    ask("lifecycle note", response_mode="packet", max_genes=2, task_type="edit")

    for q in ("handbook travel policy", "section3 expenses", "handbook page 7"):
        for party in (None, CALLER, "party-b", "PARTY-C ", "stranger"):
            ask(q, store="store-parties", **({} if party is None else {"party_id": party}))
    ask("handbook travel policy", store="store-parties", endpoint="/context/packet")

    # Refused requests: the status and the message have to match too.
    ask("")
    ask("cache", response_mode="xml")
    ask("cache", caller_model_class="huge")
    ask("cache", retrieval_profile="no-such-profile")
    ask("", endpoint="/context/packet")
    ask("   ", endpoint="/context/packet")
    ask("cache", endpoint="/context/packet", retrieval_profile="no-such-profile")
    _other_endpoints(out, ask)
    return out


def _other_endpoints(out: List[dict], ask) -> None:
    def look(path: str, store: str = "store", **params) -> None:
        params = {k: v for k, v in params.items() if v is not None}
        out.append({"id": f"q{len(out) + 1:03d}", "store": store, "body": None,
                    "endpoint": path + (f"?{urlencode(params)}" if params else "")})

    fingerprint, plan = "/fingerprint", "/context/refresh-plan"
    for profile in ("fast", "balanced", "quality"):
        for q in ("cache eviction policy", "walkchain resonance path", "beacon summary", "oddjson record", "zzzz-no-match"):
            ask(q, endpoint=fingerprint, profile=profile)
        ask("handbook travel policy", store="store-parties", endpoint=fingerprint, profile=profile)
        ask("handbook travel policy", store="store-parties", endpoint=fingerprint, profile=profile, party_id="party-b")
    for floor in (0.2, 0.5, 2, 1000, "0.5", None):
        ask("walkchain resonance", endpoint=fingerprint, score_floor=floor, max_results=3)
    for n in (1, 0, 999, "5", "many", None):
        ask("longform chapter", endpoint=fingerprint, max_results=n)
    ask("deploy", endpoint=fingerprint, profile=" Quality ",
        session_context={"active_project": "orbit", "active_files": ["cache/ttl.md"]})
    ask("cache", endpoint=fingerprint, session_context="not a dict", include_cold=True, query_type="semantic")
    ask("", endpoint=fingerprint)
    ask("cache", endpoint=fingerprint, profile="slow")
    ask("cache", endpoint=fingerprint, score_floor="high")
    ask("cache", endpoint=fingerprint, score_floor=-1)

    for q in ("cache eviction policy", "lifecycle retention window", "zzzz-no-match", "", "  "):
        ask(q, endpoint=plan)
    ask("lifecycle retention window", endpoint=plan, task_type="explain", max_genes=3)
    ask("lifecycle retention window", endpoint=plan, task_type="", max_genes="many")
    ask("handbook travel policy", store="store-parties", endpoint=plan, party_id="party-b")

    docs, owned = main_documents(), party_documents()
    kinds: Dict[str, List[str]] = {}
    for d in docs:
        kinds.setdefault(d.kind, []).append(d.gene_id)
    chain, cache = kinds["chain"], kinds["general"][0]
    for direction in ("forward", "backward", "sideways", "up"):
        for gene_id in (chain[0], chain[2], chain[8], cache, "0000000000000000"):
            look("/context/expand", gene_id=gene_id, direction=direction)
    look("/context/expand", gene_id=chain[0])
    look("/context/expand", gene_id=chain[0], k=2)
    look("/context/expand", gene_id=chain[0], k=-1, session_id="nobody")
    look("/context/expand", gene_id=chain[0], k="two")
    look("/context/expand")
    look("/context/expand", store="store-parties", gene_id=owned[1].gene_id)

    for kind in ("general", "unicode", "odd-json", "lifecycle", "cold", "chain", "busy", "forged", "config"):
        for gene_id in kinds[kind][:None if kind == "odd-json" else 1]:
            look(f"/genes/{gene_id}")
    look(f"/documents/{chain[1]}")
    look("/genes/0000000000000000")
    for doc in owned[:4]:
        look(f"/genes/{doc.gene_id}", store="store-parties")
        look(f"/genes/{doc.gene_id}", store="store-parties", party_id="party-b")

    preview = "/debug/preview"
    for profile in (None, "fast", "quality", "slow"):
        look(preview, query="walkchain resonance path", profile=profile)
    look(preview, query="beacon summary", max_genes=2)
    look(preview, query="beacon summary", max_genes=0)
    look(preview, query="beacon summary", score_floor=0.5)
    look(preview, query="beacon summary", score_floor=1000)
    look(preview, query="beacon summary", score_floor=-1)
    look(preview, query="beacon summary", score_floor="high")
    look(preview, query="")
    look(preview)
    look(preview, store="store-parties", query="handbook travel policy", party_id="party-b")
    for size in (None, 7, 256, 300):
        look("/debug/resonance", query="cache eviction policy", downsample=size)
    look("/debug/resonance", query="the and of", k=3)
    look("/debug/neighbors", query="cache", k=3)
    look("/debug/neighbors", query="cache")


def build(out_dir: Path) -> None:
    # Set before the stores are built; restored so a test run is not affected.
    saved = {k: os.environ.get(k) for k in ENV}
    os.environ.update(ENV)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        docs = main_documents()
        _write_store(out_dir / "store.db", docs, _links(docs))
        _write_store(out_dir / "store-parties.db", party_documents(), [])
        (out_dir / "queries.jsonl").write_text(
            "".join(json.dumps(q, ensure_ascii=False) + "\n" for q in queries()), encoding="utf-8", newline="\n")
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


if __name__ == "__main__":
    build(OUT)
    for item in sorted(OUT.glob("*")):
        print(f"{item.stat().st_size:>10,}  {item.name}")
