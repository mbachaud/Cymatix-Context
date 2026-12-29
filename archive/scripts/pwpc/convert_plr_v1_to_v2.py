"""Convert a schema-v1 PLR artifact (pickled sklearn estimator) to schema v2.

Run this under a scikit-learn release that can still unpickle the v1 file
(the shipped `training/models/stacked_plr.joblib` v1 was written by 1.8.0):

    python scripts/pwpc/convert_plr_v1_to_v2.py IN.joblib OUT.joblib --golden G.json

It writes the v2 artifact (fitted trees as plain lists, see
`cymatix_context/retrieval/fusion_plr.py::gbdt_to_portable`) plus its
`.sha256` sidecar, then checks the v2 evaluator against the original
classifier's `predict_proba` on random probe vectors and reports the largest
difference. `--golden` writes a few fixed vectors with the ORIGINAL
classifier's outputs for the regression test.

fusion_plr.py is loaded by file path so this runs without installing the
package's other dependencies.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
from pathlib import Path

import joblib
import numpy as np
import sklearn

REPO = Path(__file__).resolve().parents[2]


def _load_fusion_plr():
    spec = importlib.util.spec_from_file_location(
        "fusion_plr_standalone", REPO / "cymatix_context" / "retrieval" / "fusion_plr.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _probe_vectors(clf, n_random: int, seed: int) -> np.ndarray:
    """Zero vector + vectors drawn around the trees' own split thresholds,
    so the probes land on both sides of many splits."""
    nf = clf.n_features_in_
    per_feat: list[list[float]] = [[] for _ in range(nf)]
    for est in clf.estimators_[:, 0]:
        t = est.tree_
        for f, thr in zip(t.feature, t.threshold):
            if f >= 0:
                per_feat[f].append(float(thr))
    rng = np.random.default_rng(seed)
    X = np.zeros((n_random + 1, nf))
    for i in range(1, n_random + 1):
        for f in range(nf):
            if per_feat[f] and rng.random() < 0.7:
                thr = per_feat[f][rng.integers(len(per_feat[f]))]
                X[i, f] = thr + rng.normal(scale=max(abs(thr), 1e-3) * 0.05)
    return X


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("src", type=Path)
    ap.add_argument("dst", type=Path)
    ap.add_argument("--golden", type=Path, default=None)
    ap.add_argument("--n-probe", type=int, default=5000)
    args = ap.parse_args()

    fp = _load_fusion_plr()
    old = joblib.load(args.src)  # first-party artifact, sha-pinned in repo
    if old.get("schema_version") != 1:
        raise SystemExit(f"expected schema_version 1, got {old.get('schema_version')}")
    clf = old["classifier"]

    model = fp.gbdt_to_portable(clf)
    new = {k: v for k, v in old.items() if k != "classifier"}
    new["schema_version"] = fp.EXPECTED_SCHEMA_VERSION
    new["model"] = model
    new["converted_from"] = {
        "schema_version": 1,
        "sha256": hashlib.sha256(args.src.read_bytes()).hexdigest(),
        "sklearn_version": sklearn.__version__,
    }
    args.dst.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(new, args.dst)
    digest = hashlib.sha256(args.dst.read_bytes()).hexdigest()
    args.dst.with_suffix(args.dst.suffix + ".sha256").write_text(
        f"{digest}  {args.dst.name}\n", encoding="utf-8",
    )
    print(f"wrote {args.dst} sha256={digest} ({args.dst.stat().st_size} bytes)")

    port = fp.PortableGBDT(model)
    X = _probe_vectors(clf, args.n_probe, seed=0)
    p_old = clf.predict_proba(X)[:, 1]
    p_new = port.predict_proba(X)[:, 1]
    raw_old = clf.decision_function(X)
    raw_new = port.decision_function(X)
    print(f"probes={len(X)} sklearn={sklearn.__version__}")
    print(f"max |prob_B diff| = {np.max(np.abs(p_old - p_new)):.3e}  "
          f"exact={int(np.sum(p_old == p_new))}/{len(X)}")
    print(f"max |raw diff|    = {np.max(np.abs(raw_old - raw_new)):.3e}  "
          f"exact={int(np.sum(raw_old == raw_new))}/{len(X)}")
    print(f"distinct prob_B values among probes: {len(np.unique(p_old))}")

    if args.golden:
        rows = []
        for i in range(8):
            p = float(p_old[i])
            pc = max(min(p, 1.0 - 1e-3), 1e-3)
            rows.append({
                "x": [float(v) for v in X[i]],
                "prob_B": p,
                "logit": math.log(pc / (1.0 - pc)),
            })
        args.golden.write_text(json.dumps({
            "source_sha256": new["converted_from"]["sha256"],
            "sklearn_version": sklearn.__version__,
            "feat_names": new["feat_names"],
            "rows": rows,
        }, indent=1), encoding="utf-8")
        print(f"wrote golden {args.golden}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
