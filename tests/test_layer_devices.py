"""Per-layer encoder device knobs (2026-08-04 CUDA A/B enablement).

The encoder A/B needs each layer independently pinnable — GPU for fast
benchmarking, CPU as the cheaper-to-operate default — instead of the
single global [hardware] device. One knob is left, defaulting "auto"
(= inherit the global hardware resolution, i.e. today's behavior):

    [hardware]
    rerank_device = "auto"

(``dense_device``, ``splade_device`` and ``sema_device`` went with their
encoders, #593.)
"""

from __future__ import annotations

import pytest

from cymatix_context import hardware
from cymatix_context.config import Hardware, load_config


@pytest.fixture(autouse=True)
def _reset_hardware():
    hardware.reset_for_test()
    yield
    hardware.reset_for_test()


# ── config surface ───────────────────────────────────────────────────


def test_hardware_config_layer_defaults():
    hw = Hardware()
    for gone in ("dense_device", "splade_device", "sema_device"):  # removed, #593
        assert not hasattr(hw, gone), gone
    assert hw.rerank_device == "auto"


def test_layer_devices_load_from_toml(tmp_path):
    p = tmp_path / "cymatix.toml"
    p.write_text(
        "[hardware]\ndevice = \"cpu\"\nrerank_device = \"cuda\"\n",
        encoding="utf-8",
    )
    cfg = load_config(str(p))
    assert cfg.hardware.rerank_device == "cuda"


# ── resolution semantics ─────────────────────────────────────────────


def test_auto_layer_inherits_global_device():
    hardware.init_from_config(config_device="cpu")
    assert hardware.resolve_layer_device("rerank") == "cpu"


def test_explicit_cpu_layer_is_honored():
    hardware.init_from_config(
        config_device="cpu", layer_devices={"rerank": "cpu"}
    )
    assert hardware.resolve_layer_device("rerank") == "cpu"


def test_unavailable_explicit_device_falls_back_to_cpu():
    """Pinning a layer to cuda on a box whose torch has no CUDA must
    degrade to cpu with a warning, never crash. (This test box runs the
    +cpu torch wheel, so cuda genuinely probes false here.)"""
    import torch

    if torch.cuda.is_available():
        pytest.skip("box has CUDA; fallback path not exercisable")
    hardware.init_from_config(
        config_device="cpu", layer_devices={"rerank": "cuda"}
    )
    assert hardware.resolve_layer_device("rerank") == "cpu"


def test_unknown_layer_inherits_global():
    hardware.init_from_config(config_device="cpu")
    assert hardware.resolve_layer_device("nonexistent-layer") == "cpu"


# ── consumer plumbing ────────────────────────────────────────────────


def test_rerank_backend_consumes_layer_resolution():
    import inspect

    from cymatix_context.backends import rerank_backend

    src = inspect.getsource(rerank_backend)
    assert 'resolve_layer_device("rerank")' in src
