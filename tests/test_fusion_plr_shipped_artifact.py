"""The shipped PLR artifact must load on the installed scikit-learn.

`[plr] enabled = true` ships on, so a `training/models/stacked_plr.joblib`
that fails to unpickle silently drops `plr_confidence` from every
`/context/packet` (get_fuser logs a WARNING and returns None). The artifact
was pickled under scikit-learn 1.8.0 and raised
`ModuleNotFoundError: No module named '_loss'` on 1.9.0.
"""

import json
from pathlib import Path

import pytest

pytest.importorskip("numpy", reason="fusion_plr stacked head needs numpy")
pytest.importorskip("sklearn", reason="fusion_plr stacked head needs scikit-learn")
pytest.importorskip("joblib", reason="fusion_plr stacked head needs joblib")

from cymatix_context.retrieval import fusion_plr  # noqa: E402

SHIPPED = Path(__file__).resolve().parents[1] / "training" / "models" / "stacked_plr.joblib"
GOLDEN = Path(__file__).resolve().parent / "fixtures" / "plr_v1_golden.json"


@pytest.fixture(autouse=True)
def _reset_singleton():
    fusion_plr._fuser = None
    fusion_plr._load_attempted = False
    fusion_plr._load_error = None
    yield
    fusion_plr._fuser = None
    fusion_plr._load_attempted = False
    fusion_plr._load_error = None


def test_shipped_artifact_loads_on_installed_sklearn():
    fuser = fusion_plr.get_fuser(SHIPPED)
    assert fuser is not None, fusion_plr.last_load_error()
    out = fuser.query_confidence({"fts5": 1.0, "lex_anchor": 0.5}, None, 0.6)
    assert 0.0 < out["prob_B"] < 1.0


def test_shipped_artifact_reproduces_v1_classifier_outputs():
    """prob_B / logit on fixed vectors equal what the original v1 pickle gave
    under scikit-learn 1.8.0 (golden written by
    scripts/pwpc/convert_plr_v1_to_v2.py)."""
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    fuser = fusion_plr.StackedPLRFuser.load(SHIPPED)
    assert fuser.feat_names == golden["feat_names"]
    names = golden["feat_names"]
    assert len(golden["rows"]) >= 5
    for row in golden["rows"]:
        feats = dict(zip(names, row["x"]))
        cos = feats.pop("cos_q_c")
        out = fuser.query_confidence(feats, None, cos)
        # Bit-exact where the golden was written (Windows, sklearn 1.8.0);
        # exp() may differ in the last bit on other platforms.
        assert out["prob_B"] == pytest.approx(row["prob_B"], rel=1e-14, abs=0)
        assert out["logit"] == pytest.approx(row["logit"], rel=1e-12, abs=1e-15)


def test_shipped_artifact_pickles_no_classes():
    """A v2 payload holds builtin types only, so unpickling it cannot depend
    on any library's module layout."""
    import pickletools

    # joblib writes a plain pickle stream when nothing is a numpy array.
    ops = {op.name for op, _arg, _pos in pickletools.genops(SHIPPED.read_bytes())}
    assert not ops & {"GLOBAL", "STACK_GLOBAL", "REDUCE", "INST", "OBJ", "NEWOBJ", "NEWOBJ_EX"}
