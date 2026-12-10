"""Read and round-trip the legacy ``genes.embedding`` column.

The column held the 20-d SEMA (MiniLM) vector. The SEMA encoder was removed
in #593 (last tree with it: tag ``tombstone/encoders-v0.13.1``), so nothing
computes new vectors. Old stores keep theirs: they still decode onto
``Gene.embedding`` (TCM reads them) and a re-upserted gene writes its vector
back unchanged instead of dropping it.

Two on-disk encodings exist: packed little-endian fp32 BLOBs (the later write
format) and legacy JSON ``list[float]`` text. ``struct`` keeps this
numpy-free.
"""
from __future__ import annotations

import struct
from typing import Any, List, Optional

from .accel import json_loads


def embedding_to_blob(vec: List[float]) -> bytes:
    """Pack a vector as a raw little-endian fp32 BLOB (``len(vec)*4`` bytes)."""
    return struct.pack("<%df" % len(vec), *vec)


def decode_embedding(value: Any) -> Optional[List[float]]:
    """Decode a ``genes.embedding`` cell, tolerating both on-disk encodings.

    - ``bytes``/BLOB -> packed little-endian fp32
    - ``str`` -> legacy JSON ``list[float]``
    - ``None`` / empty -> ``None``
    """
    if not value:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        if len(raw) % 4:
            raise ValueError(
                f"embedding BLOB length {len(raw)} is not a multiple of 4 bytes"
            )
        return list(struct.unpack("<%df" % (len(raw) // 4), raw))
    return json_loads(value)
