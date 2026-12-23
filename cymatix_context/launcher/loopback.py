"""Is this request from the same machine? Shared by the launcher's plugin and bench guards.

Two checks, both required, because each stops a different caller:

- the peer address stops a remote client of a non-loopback ``--host``, which
  can put anything it likes in the ``Host`` header;
- the ``Host`` header stops a DNS-rebinding page, whose requests do come from
  this machine's own browser but name the attacker's host.
"""
from __future__ import annotations

import ipaddress
from typing import Optional
from urllib.parse import urlparse

from fastapi import Request

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_loopback_host_header(value: Optional[str]) -> bool:
    if not value:
        return False
    try:
        host = urlparse("//" + value.strip()).hostname
    except ValueError:
        return False
    return host is not None and host.lower() in _LOOPBACK_HOSTS


def is_loopback_peer(value: Optional[str]) -> bool:
    """True for 127.0.0.0/8, ::1 and their IPv4-mapped form; else False.

    An unknown peer (no address, or not an IP address) is not loopback.
    """
    try:
        addr = ipaddress.ip_address(value or "")
    except ValueError:
        return False
    # Older Pythons report ::ffff:127.0.0.1 as not loopback, so unwrap it.
    return (getattr(addr, "ipv4_mapped", None) or addr).is_loopback


def non_local_reason(request: Request) -> Optional[str]:
    """Why *request* is not a local one, or None when it is local."""
    if not is_loopback_host_header(request.headers.get("host")):
        return "non-loopback host"
    if not is_loopback_peer(request.client.host if request.client else None):
        return "non-loopback client"
    return None
