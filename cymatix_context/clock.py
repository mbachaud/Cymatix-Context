"""The query path's wall clock.

``CYMATIX_TEST_NOW`` (Unix seconds) freezes it, so two engines, or two runs,
can answer the same question at the same moment. Test use only: a value that
is not a positive finite number is ignored. Elapsed-time measurements keep
using ``time`` directly.
"""
from __future__ import annotations

import math
import os
import time

ENV = "CYMATIX_TEST_NOW"


def now() -> float:
    raw = os.environ.get(ENV)
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = 0.0
        if value > 0 and math.isfinite(value):
            return value
    return time.time()
