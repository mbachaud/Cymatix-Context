"""Writes ``rust/cymatix-core/tests/data/know_own_vectors.json``: what scikit-learn gives for the fit of
``[know] self_calibrate``, which the study used (``docs/benchmarks/2026-12-26-know-self-calibration.md``).

    python scripts/know_own_vectors.py
"""
import json
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

OUT = Path(__file__).resolve().parents[1] / "rust/cymatix-core/tests/data/know_own_vectors.json"


def main() -> None:
    rng = np.random.default_rng(3)
    lead = np.array([0.4, 0.0, 0.8, -0.2, 0.1, 0.6, 0.3, 0.0, 0.0])
    decoy = rng.random((60, 9)).round(6)
    target = (rng.random((60, 9)) + lead).round(6)
    model = make_pipeline(StandardScaler(), LogisticRegression(C=0.3, max_iter=5000, tol=1e-10))
    model.fit(np.vstack([target, decoy]), np.r_[np.ones(60), np.zeros(60)])
    looks = [{"target": t.tolist(), "decoy": d.tolist(), "second": d.tolist()} for t, d in zip(target, decoy)]
    rates = model.predict_proba(target)[:, 1].tolist()
    OUT.write_text(json.dumps({"looks": looks, "rates": rates}) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
