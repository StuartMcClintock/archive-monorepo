"""Which resolved addresses the gateway may connect to: public unicast only."""

from __future__ import annotations

import ipaddress

# Blocked in addition to everything `ipaddress` classifies as non-global.
_EXTRA_BLOCKED_V4 = tuple(
    ipaddress.ip_network(net)
    for net in (
        "100.64.0.0/10",  # Carrier-grade NAT; includes one cloud provider's metadata address.
        "168.63.129.16/32",  # Azure platform address: publicly numbered but host-local.
        "192.88.99.0/24",  # Deprecated 6to4 relay anycast.
    )
)
_GLOBAL_UNICAST_V6 = ipaddress.ip_network("2000::/3")
_EXTRA_BLOCKED_V6 = tuple(
    ipaddress.ip_network(net)
    for net in (
        "2001::/23",  # IETF protocol assignments, including Teredo and ORCHID.
        "2001:db8::/32",
        "2002::/16",  # 6to4 can embed private IPv4 destinations.
        "3fff::/20",  # Documentation.
    )
)


def is_public_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:  # Also refuses scoped IPv6 forms that do not parse.
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        blocked = any(ip in network for network in _EXTRA_BLOCKED_V4)
        return ip.is_global and not ip.is_multicast and not ip.is_reserved and not blocked
    # Restricting to 2000::/3 also excludes mapped, NAT64, ULA, link-local and multicast forms.
    if ip.scope_id is not None or ip not in _GLOBAL_UNICAST_V6:
        return False
    return ip.is_global and not any(ip in network for network in _EXTRA_BLOCKED_V6)
