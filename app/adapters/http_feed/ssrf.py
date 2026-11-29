"""SSRF IP policy and Authorization redirect helpers."""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable
from urllib.parse import urlsplit

_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def is_blocked_ip(raw: str) -> bool:
    """Return True when an address must not be contacted for ICS fetch."""

    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return True
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if (
        address.is_loopback
        or address.is_private
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    ):
        return True
    if address in _CGNAT:
        return True
    return False


def resolve_and_check(
    hostname: str,
    *,
    resolver: Callable[[str], list[str]] | None = None,
    allow_private_hosts: frozenset[str] = frozenset(),
) -> list[str]:
    """Resolve hostname and reject if any answer is a blocked IP."""

    resolve = resolver or _default_resolve
    try:
        answers = resolve(hostname)
    except OSError as exc:
        raise ValueError("blocked host") from exc
    if not answers:
        raise ValueError("blocked host")
    allow_private = hostname.strip().lower() in allow_private_hosts
    checked: list[str] = []
    for answer in answers:
        if allow_private:
            try:
                ipaddress.ip_address(answer)
            except ValueError as exc:
                raise ValueError("blocked host") from exc
        elif is_blocked_ip(answer):
            raise ValueError("blocked host")
        checked.append(answer)
    return checked


def same_origin_for_auth(left: str, right: str) -> bool:
    """True when Authorization may follow a redirect (scheme/host/port match)."""

    a = urlsplit(left)
    b = urlsplit(right)
    if (a.scheme or "").lower() != (b.scheme or "").lower():
        return False
    if (a.hostname or "").lower() != (b.hostname or "").lower():
        return False
    return _effective_port(a) == _effective_port(b)


def _effective_port(parts) -> int:
    if parts.port is not None:
        return parts.port
    if (parts.scheme or "").lower() == "https":
        return 443
    return 80


def _default_resolve(hostname: str) -> list[str]:
    infos = socket.getaddrinfo(hostname, None)
    found: list[str] = []
    seen: set[str] = set()
    for info in infos:
        address = str(info[4][0])
        if address not in seen:
            seen.add(address)
            found.append(address)
    return found
