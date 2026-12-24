"""The query path's wall clock.

``CYMATIX_TEST_NOW`` (Unix seconds) freezes it, so two engines, or two runs,
can answer the same question at the same moment. ``@FILE`` reads the moment
from that file at every call, so a test can move the clock. Test use only: a
value that is not a positive finite number is ignored. Elapsed-time
measurements keep using ``time`` directly.
"""
from __future__ import annotations

import math
import os
import time
from typing import Optional

ENV = "CYMATIX_TEST_NOW"


def frozen_at() -> Optional[float]:
    """The moment the clock is frozen at, or None when it runs."""
    raw = os.environ.get(ENV)
    if raw:
        try:
            if raw.startswith("@"):
                with open(raw[1:], encoding="utf-8") as fh:
                    raw = fh.read()
            value = float(raw)
        except (OSError, ValueError):
            value = 0.0
        if value > 0 and math.isfinite(value):
            return value
    return None


def now() -> float:
    frozen = frozen_at()
    return time.time() if frozen is None else frozen
