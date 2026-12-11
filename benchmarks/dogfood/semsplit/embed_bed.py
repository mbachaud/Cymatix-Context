"""EXPERIMENTAL: embed every gene of a bed with EmbeddingGemma 2 into a sidecar (never the bed).

Part of the lexical/semantic split + System One gate test (2026-12-11). Resumable:
one unit = one rowid shard; each finished shard is written atomically as
``<out>/shards/<start>.npz`` (gene_ids + float16 768-d L2-normalized vectors) and
skipped on rerun. ``<out>/run.lock`` claims the output dir. ``--wait-for-lock``
waits until another run's lock is gone (so two arms never share the GPU).

Usage (from any cwd):
  python -I embed_bed.py --bed BED.db --out OUT_DIR --max-seq-length 512 --batch 16
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MODEL_ID = "google/embeddinggemma-2"


def log(out: Path, msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    with open(out / "progress.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True,
                           text=True, timeout=20, creationflags=NO_WINDOW)
        return str(pid) in r.stdout
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def lock_held(lock: Path) -> bool:
    if not lock.exists():
        return False
    try:
        pid = int(json.loads(lock.read_text(encoding="utf-8"))["pid"])
    except (ValueError, KeyError, OSError):
        return True  # unreadable lock: treat as held, a human decides
    return pid_alive(pid)


def gpu_used_mib() -> int | None:
    try:
        o = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=20, creationflags=NO_WINDOW)
        return int(o.stdout.strip().splitlines()[0])
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bed", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--max-seq-length", type=int, required=True)
    ap.add_argument("--batch", type=int, required=True)
    ap.add_argument("--shard-rows", type=int, default=8192)
    ap.add_argument("--limit-shards", type=int, default=0, help="smoke: stop after N shards")
    ap.add_argument("--wait-for-lock", default=None,
                    help="path of another run's run.lock; wait until it is released first")
    a = ap.parse_args()

    out = Path(a.out)
    (out / "shards").mkdir(parents=True, exist_ok=True)
    lock = out / "run.lock"
    if lock_held(lock):
        print(f"ERROR: {lock} is held by a live process", file=sys.stderr)
        return 3
    lock.write_text(json.dumps({"pid": os.getpid(), "started": time.time()}), encoding="utf-8")
    try:
        if a.wait_for_lock:
            other = Path(a.wait_for_lock)
            waited = 0
            while lock_held(other):
                if waited % 600 == 0:
                    log(out, f"waiting for {other} to be released")
                time.sleep(30)
                waited += 30
        return run(a, out)
    finally:
        lock.unlink(missing_ok=True)


def run(a, out: Path) -> int:
    import numpy as np
    import torch
    from sentence_transformers import SentenceTransformer

    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    bed = Path(a.bed)
    con = sqlite3.connect(f"file:{bed.as_posix()}?mode=ro", uri=True)
    lo, hi, n_genes = con.execute("SELECT MIN(rowid), MAX(rowid), COUNT(*) FROM genes").fetchone()
    starts = list(range(lo, hi + 1, a.shard_rows))
    done = {int(p.stem) for p in (out / "shards").glob("*.npz")}
    todo = [s for s in starts if s not in done]
    if a.limit_shards:
        todo = todo[: a.limit_shards]

    model = SentenceTransformer(MODEL_ID, device="cuda", model_kwargs={"dtype": torch.bfloat16})
    model.max_seq_length = a.max_seq_length
    p = next(model.parameters())
    manifest = {
        "experimental": True,
        "purpose": "lexical/semantic split + System One gate test, semantic arm vectors",
        "script": str(Path(__file__).resolve()),
        "git_head": subprocess.run(["git", "-C", str(Path(__file__).resolve().parent), "rev-parse", "HEAD"],
                                   capture_output=True, text=True, timeout=20,
                                   creationflags=NO_WINDOW).stdout.strip(),
        "bed": str(bed), "bed_bytes": bed.stat().st_size,
        "genes_counted_now": n_genes, "rowid_min": lo, "rowid_max": hi,
        "shards_total": len(starts), "shards_done_at_start": len(done), "shard_rows": a.shard_rows,
        "model": MODEL_ID,
        "model_snapshots_cached": sorted(p.name for p in (
            Path.home() / ".cache/huggingface/hub/models--google--embeddinggemma-2/snapshots").glob("*")),
        "loaded": {"max_seq_length": model.max_seq_length, "batch": a.batch,
                   "param_dtype": str(p.dtype), "device": str(p.device),
                   "prompt": model.prompts["document"], "stored_dim": 768,
                   "stored_dtype": "float16", "normalized": True},
        "versions": {"python": platform.python_version(), "torch": torch.__version__,
                     "sentence_transformers": __import__("sentence_transformers").__version__,
                     "transformers": __import__("transformers").__version__, "numpy": np.__version__},
        "gpu_used_mib_after_load": gpu_used_mib(),
        "started": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    (out / f"manifest_{time.strftime('%Y%m%d_%H%M%S')}.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8")
    log(out, f"genes={n_genes} shards total={len(starts)} done={len(done)} todo={len(todo)} "
             f"msl={model.max_seq_length} batch={a.batch} dtype={p.dtype}")

    t0 = time.perf_counter()
    rows_done = 0
    for i, s in enumerate(todo, 1):
        rows = con.execute("SELECT gene_id, content FROM genes WHERE rowid >= ? AND rowid < ? "
                           "ORDER BY rowid", (s, s + a.shard_rows)).fetchall()
        ids = np.array([r[0] for r in rows])
        if rows:
            emb = model.encode([r[1] or "" for r in rows], prompt_name="document",
                               batch_size=a.batch, normalize_embeddings=True,
                               convert_to_numpy=True, show_progress_bar=False)
            if not np.isfinite(emb).all():
                log(out, f"ERROR: non-finite vectors in shard {s}; stopping")
                return 4
            vec = emb.astype(np.float16)
        else:
            vec = np.zeros((0, 768), dtype=np.float16)
        tmp = out / "shards" / f"{s}.tmp.npz"
        np.savez(tmp, gene_ids=ids, vectors=vec)
        os.replace(tmp, out / "shards" / f"{s}.npz")
        rows_done += len(rows)
        dt = time.perf_counter() - t0
        rate = rows_done / dt if dt else 0.0
        remaining = sum(1 for _ in todo[i:]) * a.shard_rows
        log(out, f"shard {s} rows={len(rows)} [{len(done) + i}/{len(starts)}] "
                 f"{rate:.1f} docs/s eta={remaining / rate / 3600 if rate else 0:.2f} h "
                 f"gpu={gpu_used_mib()} MiB")
    log(out, f"DONE this session: {rows_done} rows in {(time.perf_counter() - t0) / 3600:.2f} h")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
