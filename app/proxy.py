"""Trusted-proxy peer checks and client IP / rate-limit key helpers."""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable, Mapping
from typing import Any

_LOOPBACK = frozenset({"127.0.0.1", "::1"})


def parse_cidrs(raw: str | Iterable[str]) -> tuple[Any, ...]:
    """Parse comma-separated or iterable CIDR/IP strings; skip invalid entries."""

    if isinstance(raw, str):
        parts = [item.strip() for item in raw.split(",") if item.strip()]
    else:
        parts = [str(item).strip() for item in raw if str(item).strip()]
    found: list[Any] = []
    for part in parts:
        try:
            found.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            continue
    return tuple(found)


def peer_ip(scope: Mapping[str, Any]) -> str:
    client = scope.get("client")
    if isinstance(client, tuple | list) and client:
        return str(client[0])
    return "unknown"


def peer_is_trusted(scope: Mapping[str, Any], trusted_cidrs: Iterable[Any]) -> bool:
    networks = tuple(trusted_cidrs)
    if not networks:
        return False
    raw = peer_ip(scope)
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return False
    return any(address in network for network in networks)


def peer_is_loopback(scope: Mapping[str, Any]) -> bool:
    raw = peer_ip(scope)
    if raw in _LOOPBACK:
        return True
    try:
        return ipaddress.ip_address(raw).is_loopback
    except ValueError:
        return False


def client_ip(
    scope: Mapping[str, Any],
    headers: Mapping[str, str],
    *,
    trusted_cidrs: Iterable[Any] = (),
) -> str:
    """Return client IP; honor X-Forwarded-For only from a trusted proxy peer."""

    if peer_is_trusted(scope, trusted_cidrs):
        forwarded = headers.get("x-forwarded-for", "")
        if forwarded:
            parts = [part.strip() for part in forwarded.split(",") if part.strip()]
            if parts:
                # Caddy (and most reverse proxies) append the connecting client, so
                # the right-most entry is what the trusted peer observed.
                return parts[-1]
    return peer_ip(scope)


def request_scheme(
    scope: Mapping[str, Any],
    headers: Mapping[str, str],
    *,
    trusted_cidrs: Iterable[Any] = (),
) -> str:
    """Return request scheme; honor X-Forwarded-Proto only from a trusted peer."""

    if peer_is_trusted(scope, trusted_cidrs):
        forwarded = (
            headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
        )
        if forwarded in {"http", "https"}:
            return forwarded
    return str(scope.get("scheme", "http")).lower()


def header_has_duplicate(scope: Mapping[str, Any], name: str) -> bool:
    target = name.lower().encode("latin-1")
    count = 0
    for header_name, _value in scope.get("headers", []):
        if header_name.lower() == target:
            count += 1
            if count > 1:
                return True
    return False
