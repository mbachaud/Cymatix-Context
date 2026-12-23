"""Record the settings Python loads from a range of config files.

    python scripts/parity/config_vectors.py    # writes rust/cymatix-core/tests/data/

Each case is a config text (or none) and an environment. ``expect`` is the
loaded config, or null when Python refuses to load it. ``profiles`` holds the
[retrieval] and [budget] values each named profile runs with.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from cymatix_context.config import load_config  # noqa: E402
from cymatix_context.exceptions import ConfigError  # noqa: E402
from cymatix_context.retrieval.profiles import resolve_profile  # noqa: E402

OUT = REPO / "rust" / "cymatix-core" / "tests" / "data" / "config_vectors.json"
PARITY = REPO / "tests" / "parity"

Case = Tuple[str, Optional[str], Dict[str, str]]


def cases() -> List[Case]:
    shipped = (REPO / "cymatix.toml").read_text(encoding="utf-8")
    out: List[Case] = [
        ("no file", None, {}),
        ("empty file", "", {}),
        ("shipped", shipped, {}),
        *((f"parity {v}", (PARITY / f"config-{v}.toml").read_text(encoding="utf-8"), {})
          for v in ("tight", "canonical", "fulltext")),
        ("malformed", "[budget\nmax_genes_per_turn = 3", {}),
        ("unknown keys and sections", "[budget]\nmax_gene = 3\nmax_genes_per_turn = 9\n[nope]\na = 1\n", {}),
        ("section is not a table", "budget = 3\nretrieval = \"x\"\n[genome]\npath = \"a.db\"\n", {}),
        ("aliases", "[compressor]\ntimeout = 5\n[knowledge_store]\npath = \"alias.db\"\n"
                    "[budget]\nretrieval_tokens = 900\nmax_docs_per_turn = 7\n", {}),
        ("aliases lose to old names", "[knowledge_store]\npath = \"new.db\"\n[genome]\npath = \"old.db\"\n"
                                      "[budget]\nmax_docs_per_turn = 7\nmax_genes_per_turn = 8\n", {}),
        ("numbers of another type", "[retrieval]\nfts5_weight = 3\nrrf_k = 41.9\nrerank_band_delta = \"0.25\"\n"
                                    "rerank_depth = \" 1_0 \"\nquery_title_min_terms = true\nrerank_enabled = 0\n"
                                    "filename_anchor_enabled = \"false\"\n", {}),
        ("ratios must be positive", "[budget]\ntier_tight_ratio = 0\ntier_focused_ratio = \"x\"\n"
                                    "tier_hard_floor_frac = -1.0\ntier_lagrange_frac = \"0.5\"\n"
                                    "[abstain]\nratio_threshold = -2\nratio_threshold_rrf_norm = 1.25\n", {}),
        ("bad freshness basis", "[context]\nfreshness_basis = \" Sundial\"\n", {}),
        ("freshness basis is folded", "[context]\nfreshness_basis = \" SOURCE \"\n", {}),
        ("removed knobs", "[retrieval]\ndense_embedding_enabled = true\nfusion_mode = \"additive\"\n"
                          "blend_mode = \"legacy\"\npki_enabled = true\n[ingestion]\nsplade_enabled = true\n"
                          "[context]\ncold_tier_enabled = true\n", {}),
        ("abstain per class", "[abstain]\nmode = \"per_classifier\"\n[abstain.default]\nabstain_top = 1\n"
                              "[abstain.factual]\ntight_top = 9.5\n", {}),
        ("abstain bad mode", "[abstain]\nmode = \"sometimes\"\n", {}),
        ("know partly bad", "[know]\nemit_floor = \"high\"\ns_ref = 2\nbetas = [1, 2]\nstale_after_days = -4\n"
                            "neutral = [0.1, 0.2]\nfitted_inputs = [\"height\"]\ncalibrated_on_n = 12\n", {}),
        ("know complete", "[know]\nbetas = [1, 2, 3, 4, 5, 6]\nneutral = [0, 1, 2, 3, 4]\nstale_after_days = \"7\"\n"
                          "fitted_inputs = [\"top_score\", \"score_gap\"]\ncalibrated_at = \"2026-01-01\"\n", {}),
        ("cymatics", "[cymatics]\nenabled = false\npeak_width = 2\ndistance_metric = \"COSINE\"\n", {}),
        ("synonyms", "[synonyms]\nzebra = [\"horse\", \"stripe\"]\nant = []\n\"two words\" = [\"b\"]\n", {}),
        ("empty maps", "[retrieval]\nrerank_combinator_by_class = {}\nrerank_enabled_by_class = { factual = false }\n"
                       "[budget]\ndecoder_mode_overrides = { small = \"minimal\" }\n", {}),
        ("profiles", "[retrieval]\nrrf_k = 33\n[retrieval_profiles.code]\ndescription = \"code\"\nrrf_k = 5\n"
                     "tantivy_meta_boost = 2\nmin_delivered_docs = 3\nrerank_combinator_by_class = { default = \"off\" }\n"
                     "[retrieval_profiles.plain]\ndescription = \"nothing set\"\n", {}),
        ("store path from env", "[genome]\npath = \"file.db\"\n", {"CYMATIX_STORE_PATH": "env.db"}),
        ("both store paths", None, {"CYMATIX_STORE_PATH": "new.db", "CYMATIX_GENOME_PATH": "old.db"}),
        ("party from env", "[session]\ndefault_party_id = \"file\"\n", {"CYMATIX_PARTY_ID": "  env-party "}),
        ("blank party in env", "[session]\ndefault_party_id = \"file\"\n", {"CYMATIX_PARTY_ID": "  "}),
        ("server env", "[server]\nport = 1\n", {
            "CYMATIX_SERVER_PORT": "4000", "CYMATIX_SERVER_UPSTREAM": "http://u", "CYMATIX_BENCH_ENABLED": " Yes ",
            "CYMATIX_SERVER_UPSTREAM_TIMEOUT": "2.5", "CYMATIX_ADMIN_TOKEN": "t", "CYMATIX_SERVER_REQUIRE_AUTH": "on",
            "CYMATIX_SERVER_MAX_REQUEST_BYTES": "99", "CYMATIX_SERVER_RATE_LIMIT_RPM": "6"}),
        ("bad numbers in env", "[server]\nport = 12\n", {
            "CYMATIX_SERVER_PORT": "http", "CYMATIX_SERVER_UPSTREAM_TIMEOUT": "soon",
            "CYMATIX_SERVER_MAX_REQUEST_BYTES": "1.5", "CYMATIX_SERVER_RATE_LIMIT_RPM": ""}),
        ("encoder url from env", "[encoder_daemon]\nurl = \"http://file\"\n", {"CYMATIX_ENCODER_URL": "http://env"}),
        ("tagger from env", None, {"CYMATIX_TAGGER_IMPL": " SPACY ", "CYMATIX_DEFER_INDEXES": "off"}),
    ]
    refused = {
        "port is not a number": "[server]\nport = \"http\"\n",
        "weight is a list": "[retrieval]\nfts5_weight = [1]\n",
        "unknown wire format": "[budget]\nwire_format = \"xml\"\n",
        "too many companions": "[budget]\ncompanion_chunks = 33\n",
        "negative floor": "[budget]\nmin_delivered_docs = -1\n",
        "no rerank depth": "[retrieval]\nrerank_depth = 0\n",
        "unknown fusion": "[retrieval]\nfusion_mode = \"sum\"\n",
        "negative boost": "[retrieval]\ntantivy_stem_boost = -0.5\n",
        "unknown schema": "[retrieval]\ntantivy_schema = \"v3\"\n",
        "unknown query class": "[retrieval]\nrerank_combinator_by_class = { poem = \"off\" }\n",
        "unknown combinator": "[retrieval]\nrerank_combinator_by_class = { default = \"best\" }\n",
        "class switch is not a bool": "[retrieval]\nrerank_enabled_by_class = { default = 1 }\n",
        "cascade goes down": "[retrieval]\nrerank_cascade_depths = [50, 20]\n",
        "per class without default": "[abstain]\nmode = \"per_classifier\"\n",
        "unknown tagger": "[ingestion]\ntagger_impl = \"llm\"\n",
        "profile key is unknown": "[retrieval_profiles.a]\nnope = 1\n",
        "profile key is not per request": "[retrieval_profiles.a]\ntantivy_schema = \"v1\"\n",
        "profile value has the wrong type": "[retrieval_profiles.a]\nrrf_k = 2.0\n",
        "profile value is out of range": "[retrieval_profiles.a]\nrerank_depth = 0\n",
        "profile combinator is unknown": "[retrieval_profiles.a]\nrerank_combinator = \"best\"\n",
        "default profile sets a knob": "[retrieval_profiles.default]\nrrf_k = 2\n",
        "profile is not a table": "[retrieval_profiles]\na = 1\n",
    }
    return out + [(name, text, {}) for name, text in refused.items()]


def run(text: Optional[str], env: Dict[str, str], folder: Path) -> Dict[str, Any]:
    path = folder / "case.toml"
    path.unlink(missing_ok=True)
    if text is not None:
        path.write_text(text, encoding="utf-8", newline="\n")
    clean = {k: v for k, v in os.environ.items() if not k.startswith("CYMATIX_")}
    with mock.patch.dict(os.environ, {**clean, **env}, clear=True):
        try:
            cfg = load_config(str(path))
        except (TypeError, ValueError, ConfigError):
            return {"expect": None}
        profiles = {}
        for name in cfg.retrieval_profiles:
            override = resolve_profile(cfg, name)
            overlaid = override.overlay(cfg) if override else cfg
            profiles[name] = {"changed": override is not None, "retrieval": dataclasses.asdict(overlaid.retrieval),
                              "budget": dataclasses.asdict(overlaid.budget)}
        return {"expect": dataclasses.asdict(cfg), "profiles": profiles}


def main() -> int:
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as folder:
        rows = [{"name": name, "text": text, "env": env, **run(text, env, Path(folder))}
                for name, text, env in cases()]
    names = [r["name"] for r in rows]
    assert len(set(names)) == len(names)
    refused = names[names.index("port is not a number"):]
    wrong = [r["name"] for r in rows if (r["expect"] is None) != (r["name"] in refused)]
    if wrong:
        raise SystemExit(f"Python did not do what these cases expect: {wrong}")
    OUT.write_text("[\n" + ",\n".join(json.dumps(r) for r in rows) + "\n]\n", encoding="utf-8", newline="\n")
    print(len(rows), "cases,", len(refused), "refused,", OUT.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
