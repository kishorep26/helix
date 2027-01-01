"""Decide which addresses Helix may open.

Helix fetches whatever a settings file, a stranger or a redirect names. Without this, any of them
could make it read from the network it runs in: a router, a database, or the address where cloud
machines hand out their own credentials.
"""

from __future__ import annotations

import ipaddress

#: Written out instead of trusting `is_global` alone, which changes between Python versions and
#: accepts multicast, IPv4 addresses inside IPv6 ones, and Azure's internal service address.
#: https://www.iana.org/assignments/iana-ipv4-special-registry
_NOT_PUBLIC = tuple(
    ipaddress.ip_network(network)
    for network in (
        "0.0.0.0/8",  # "this machine"
        "10.0.0.0/8",  # private
        "100.64.0.0/10",  # shared by providers; Alibaba's machine credentials
        "127.0.0.0/8",  # this machine
        "168.63.129.16/32",  # Azure's internal services
        "169.254.0.0/16",  # link-local; machine credentials on most clouds
        "172.16.0.0/12",  # private
        "192.0.0.0/24",  # protocol use; Oracle's machine credentials
        "192.0.2.0/24",  # documentation
        "192.88.99.0/24",  # retired IPv6 relays
        "192.168.0.0/16",  # private
        "198.18.0.0/15",  # test networks
        "198.51.100.0/24",  # documentation
        "203.0.113.0/24",  # documentation
        "224.0.0.0/4",  # multicast
        "240.0.0.0/4",  # reserved, and broadcast
        "2001::/23",  # protocol use, among them Teredo, which carries an IPv4 address
        "2001:db8::/32",  # documentation
        "2002::/16",  # 6to4, which carries an IPv4 address
        "3fff::/20",  # documentation
    )
)
#: The only part of IPv6 from which public addresses are given out.
_PUBLIC_IPV6 = ipaddress.IPv6Network("2000::/3")
#: How a network with only IPv6 shows an IPv4 address: in the last 32 bits.
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")


def is_public(address: str) -> bool:
    """Whether a numeric address belongs to a public server."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip in _NAT64:
        ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if isinstance(ip, ipaddress.IPv6Address) and ip not in _PUBLIC_IPV6:
        return False
    return ip.is_global and not any(ip in network for network in _NOT_PUBLIC)
