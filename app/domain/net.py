"""Pure network identity helpers (no sockets or HTTP)."""

from __future__ import annotations

import ipaddress


def failed_auth_key(client_address: str) -> str:
    """Bucket key for failed-auth limits.

    IPv4 uses the full address. IPv6 aggregates to a /64 so rotating addresses
    inside one network cannot bypass the limit with a /128 per attempt.
    """

    text = (client_address or "unknown").strip() or "unknown"
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return f"ip:{text}"
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return f"ip:{address.ipv4_mapped}"
        network = ipaddress.ip_network(f"{address}/64", strict=False)
        return f"ip6:{network.network_address}/64"
    return f"ip:{address}"
