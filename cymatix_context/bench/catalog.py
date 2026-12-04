"""Catalog of GitHub-accessible benchmark suites supported by the bench harness."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class BenchmarkSuite:
    """Metadata and default local paths for a benchmark suite."""

    id: str
    name: str
    category: str
    source_repo: str
    source_url: str
    description: str
    approx_queries: int
    default_queries_path: str = ""
    default_gold_path: str = ""

    def as_dict(self, repo_root: Path) -> Dict[str, Any]:
        q_abs = (repo_root / self.default_queries_path) if self.default_queries_path else None
        g_abs = (repo_root / self.default_gold_path) if self.default_gold_path else None
        available = True if not self.default_queries_path else bool(q_abs and q_abs.exists())
        return {
            "id": self.id,
            "name": self.name,
            "category": self.category,
            "source_repo": self.source_repo,
            "source_url": self.source_url,
            "description": self.description,
            "approx_queries": self.approx_queries,
            "default_queries_path": self.default_queries_path,
            "default_gold_path": self.default_gold_path if (g_abs and g_abs.exists()) else self.default_gold_path,
            "available_locally": available,
        }


BENCHMARK_SUITES: Tuple[BenchmarkSuite, ...] = (
    BenchmarkSuite(
        id="enterpriserag_10k",
        name="EnterpriseRAG-Bench (10k)",
        category="Enterprise RAG",
        source_repo="onyx-dot-app/EnterpriseRAG-Bench",
        source_url="https://github.com/onyx-dot-app/EnterpriseRAG-Bench",
        description="10k-document EnterpriseRAG slice with resolved needles and gold citations.",
        approx_queries=100,
        default_queries_path="benchmarks/dogfood/erb/needles_resolved_erb10k.json",
        default_gold_path="benchmarks/dogfood/erb/gold_by_needle_erb10k.json",
    ),
    BenchmarkSuite(
        id="enterpriserag_50k",
        name="EnterpriseRAG-Bench (50k)",
        category="Enterprise RAG",
        source_repo="onyx-dot-app/EnterpriseRAG-Bench",
        source_url="https://github.com/onyx-dot-app/EnterpriseRAG-Bench",
        description="50k-document EnterpriseRAG slice with resolved needles and gold citations.",
        approx_queries=250,
        default_queries_path="benchmarks/dogfood/erb/needles_resolved_erb50k.json",
        default_gold_path="benchmarks/dogfood/erb/gold_by_needle_erb50k.json",
    ),
    BenchmarkSuite(
        id="enterpriserag_full",
        name="EnterpriseRAG-Bench (Full 470)",
        category="Enterprise RAG",
        source_repo="onyx-dot-app/EnterpriseRAG-Bench",
        source_url="https://github.com/onyx-dot-app/EnterpriseRAG-Bench",
        description="Full 470-question EnterpriseRAG-Bench evaluation set.",
        approx_queries=470,
        default_queries_path="benchmarks/dogfood/erb/needles_resolved_v09x_full.json",
        default_gold_path="benchmarks/dogfood/erb/gold_by_needle_v09x.json",
    ),
    BenchmarkSuite(
        id="beir_scifact",
        name="BEIR · SciFact",
        category="BEIR",
        source_repo="beir-cellar/beir",
        source_url="https://github.com/beir-cellar/beir",
        description="Scientific claim verification retrieval benchmark (300 test queries).",
        approx_queries=300,
        default_queries_path="benchmarks/beir/scifact/queries.jsonl",
        default_gold_path="benchmarks/beir/scifact/gold.json",
    ),
    BenchmarkSuite(
        id="beir_fiqa",
        name="BEIR · FiQA-2018",
        category="BEIR",
        source_repo="beir-cellar/beir",
        source_url="https://github.com/beir-cellar/beir",
        description="Financial opinion QA retrieval benchmark (648 test queries).",
        approx_queries=648,
        default_queries_path="benchmarks/beir/fiqa/queries.jsonl",
        default_gold_path="benchmarks/beir/fiqa/gold.json",
    ),
    BenchmarkSuite(
        id="beir_nfcorpus",
        name="BEIR · NFCorpus",
        category="BEIR",
        source_repo="beir-cellar/beir",
        source_url="https://github.com/beir-cellar/beir",
        description="Medical / nutrition information retrieval benchmark (323 test queries).",
        approx_queries=323,
        default_queries_path="benchmarks/beir/nfcorpus/queries.jsonl",
        default_gold_path="benchmarks/beir/nfcorpus/gold.json",
    ),
    BenchmarkSuite(
        id="beir_arguana",
        name="BEIR · ArguAna",
        category="BEIR",
        source_repo="beir-cellar/beir",
        source_url="https://github.com/beir-cellar/beir",
        description="Counter-argument retrieval benchmark (1,406 test queries).",
        approx_queries=1406,
        default_queries_path="benchmarks/beir/arguana/queries.jsonl",
        default_gold_path="benchmarks/beir/arguana/gold.json",
    ),
    BenchmarkSuite(
        id="beir_trec_covid",
        name="BEIR · TREC-COVID",
        category="BEIR",
        source_repo="beir-cellar/beir",
        source_url="https://github.com/beir-cellar/beir",
        description="Biomedical literature retrieval benchmark (50 topics).",
        approx_queries=50,
        default_queries_path="benchmarks/beir/trec-covid/queries.jsonl",
        default_gold_path="benchmarks/beir/trec-covid/gold.json",
    ),
    BenchmarkSuite(
        id="repobench",
        name="RepoBench-R (Code Retrieval)",
        category="Code",
        source_repo="Leolty/repobench",
        source_url="https://github.com/Leolty/repobench",
        description="Repository-level cross-file code retrieval benchmark.",
        approx_queries=200,
        default_queries_path="benchmarks/repobench/queries.jsonl",
        default_gold_path="benchmarks/repobench/gold.json",
    ),
    BenchmarkSuite(
        id="coderag",
        name="CodeRAG-Bench",
        category="Code",
        source_repo="code-rag-bench/code-rag-bench",
        source_url="https://github.com/code-rag-bench/code-rag-bench",
        description="Code retrieval-augmented generation benchmark across libraries and repos.",
        approx_queries=200,
        default_queries_path="benchmarks/coderag/queries.jsonl",
        default_gold_path="benchmarks/coderag/gold.json",
    ),
    BenchmarkSuite(
        id="builtin_smoke",
        name="Built-in Smoke Set (Offline)",
        category="Smoke",
        source_repo="mbachaud/Cymatix-Context",
        source_url="https://github.com/mbachaud/Cymatix-Context",
        description="5 built-in offline queries for fast connector & router sanity checks.",
        approx_queries=5,
        default_queries_path="",
        default_gold_path="",
    ),
)

_SUITES_BY_ID: Dict[str, BenchmarkSuite] = {s.id: s for s in BENCHMARK_SUITES}


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def list_benchmark_suites(repo_root: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Return all known GitHub-accessible benchmark suites with local availability."""
    root = Path(repo_root) if repo_root is not None else _default_repo_root()
    return [s.as_dict(root) for s in BENCHMARK_SUITES]


def resolve_suite(suite_id: str, repo_root: Optional[Path] = None) -> Optional[Tuple[str, str]]:
    """Resolve *suite_id* to (queries_path, gold_path) or None if unknown."""
    suite = _SUITES_BY_ID.get((suite_id or "").strip())
    if suite is None:
        return None
    if not suite.default_queries_path:
        return ("", "")
    root = Path(repo_root) if repo_root is not None else _default_repo_root()
    q_path = str(root / suite.default_queries_path)
    g_path = str(root / suite.default_gold_path) if suite.default_gold_path else ""
    return (q_path, g_path)
