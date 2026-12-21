"""Where a process's party name comes from.

One resolver for the server's anonymous attribution, the MCP server's
ingest and presence identity, and the memory syncer, so they all name the
same party.

Precedence: ``CYMATIX_PARTY_ID`` > ``CYMATIX_DEVICE`` > ``CYMATIX_PARTY``
(legacy) > nothing (callers fall back to the hostname).

``CYMATIX_DEVICE`` used to be read both as the party name and as the
hardware pin. It is still read as either, by value: one of the hardware
device names (``auto``, ``cuda``, ``rocm``, ``mps``, ``cpu``) is a hardware
pin and never a party, any other value is a party name and never a hardware
pin. ``CYMATIX_HARDWARE_DEVICE`` is the unambiguous hardware pin.
"""

from __future__ import annotations

import os
from typing import Mapping, Optional

# Kept in step with ``hardware._VALID_DEVICES`` (pinned by a test); not
# imported from there so this module stays dependency-free.
HARDWARE_DEVICE_NAMES = frozenset({"auto", "cuda", "rocm", "mps", "cpu"})

_PARTY_ENV_KEYS = ("CYMATIX_PARTY_ID", "CYMATIX_DEVICE", "CYMATIX_PARTY")


def is_hardware_device_name(value: Optional[str]) -> bool:
    return bool(value) and str(value).strip().lower() in HARDWARE_DEVICE_NAMES


def env_party_id(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The party name set in the environment, trimmed, or None.

    Case is left as given; callers normalise with their own token rule.
    """
    env = os.environ if environ is None else environ
    for key in _PARTY_ENV_KEYS:
        value = (env.get(key) or "").strip()
        if not value:
            continue
        if key == "CYMATIX_DEVICE" and is_hardware_device_name(value):
            continue
        return value
    return None
