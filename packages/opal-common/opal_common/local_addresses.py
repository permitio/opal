"""Which hosts are the machine OPAL runs on, or its link.

OPAL refuses to fetch from them on behalf of whoever names the URL, unless
the operator allows it: opal-server for a scope's policy source
(OPAL_SCOPES_GIT_ALLOW_LOCAL_ADDRESSES), opal-client for a data source entry
(OPAL_DATA_UPDATE_ALLOW_LOCAL_ADDRESSES). Private ranges (10.0.0.0/8 and the
like) are not local, but one may still be the machine's own address
(is_own_address), which opal-client refuses on its policy store's port.
"""

import errno
import ipaddress
import re
import socket

# Names that resolve to this machine whatever DNS says: localhost and its
# subdomains (RFC 6761), and the names Debian's /etc/hosts gives ::1.
_LOCAL_NAMES = frozenset({"localhost", "ip6-localhost", "ip6-loopback"})
# 0.0.0.0/8, "this network": a connect to 0.0.0.0 reaches this machine.
_THIS_NETWORK = ipaddress.IPv4Network("0.0.0.0/8")
# IPv6 prefixes whose last 32 bits are an IPv4 address that the packets may
# reach: NAT64's well-known prefix (RFC 6052), which a DNS64 resolver answers
# with, and the deprecated IPv4-compatible addresses (::a.b.c.d).
_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.IPv6Network("::/96")
# The cloud metadata and platform addresses that are not link-local. The IPv6
# ones are in fd00::/8, among private addresses; Azure's is a public address.
_METADATA_ADDRESSES = frozenset(
    {
        # Alibaba Cloud ECS's instance metadata service
        ipaddress.IPv4Address("100.100.100.200"),
        # Amazon EC2's instance metadata service, over IPv6
        ipaddress.IPv6Address("fd00:ec2::254"),
        # The Amazon EKS Pod Identity Agent, over IPv6 (169.254.170.23 over IPv4)
        ipaddress.IPv6Address("fd00:ec2::23"),
        # Google Compute Engine's metadata server, on IPv6-only instances
        ipaddress.IPv6Address("fd20:ce::254"),
        # Oracle Cloud Infrastructure's instance metadata service, on IPv6-only VNICs
        ipaddress.IPv6Address("fd00:c1::a9fe:a9fe"),
        # Azure's platform address, served to each virtual machine by its host
        ipaddress.IPv4Address("168.63.129.16"),
    }
)
# What a resolver may read as an IPv4 address in one of inet_aton's forms
# (127.1, 2130706433, 0x7f000001, 0177.0.0.1).
_INET_ATON_CHARS = re.compile(r"[0-9a-fA-FxX.]+")


def is_local_host(host: str) -> bool:
    """Whether ``host`` names this machine or its link.

    Args:
        host: A host name or an IP address, lowercased, without brackets, a
            port, a zone or a trailing dot.

    Returns:
        True for the name localhost or one of its subdomains, another name
        the system gives the loopback address (_LOCAL_NAMES), or a loopback,
        link-local, unspecified (0.0.0.0/8) or cloud metadata or platform
        address (_METADATA_ADDRESSES), in any form a resolver reads as one
        (inet_aton's 127.1) or an IPv6 address that carries one (IPv4-mapped,
        NAT64's well-known prefix, 6to4, IPv4-compatible).
    """
    if host in _LOCAL_NAMES or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not _INET_ATON_CHARS.fullmatch(host):
            return False
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return False
    if isinstance(address, ipaddress.IPv6Address):
        carried = _carried_ipv4(address)
        if carried is not None:
            address = carried
    if isinstance(address, ipaddress.IPv4Address) and address in _THIS_NETWORK:
        return True
    if address in _METADATA_ADDRESSES:
        return True
    return address.is_loopback or address.is_link_local or address.is_unspecified


def _carried_ipv4(address: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address ``address`` carries, or None.

    It is an IPv4-mapped one's, a 6to4 one's (2002::/16), or the last 32 bits
    of one in NAT64's well-known prefix or among the IPv4-compatible addresses
    (which turns ::1 into 0.0.0.1, and :: into 0.0.0.0, both still local);
    None for any other.
    """
    if address.ipv4_mapped is not None:
        return address.ipv4_mapped
    if address.sixtofour is not None:
        return address.sixtofour
    if address in _NAT64_WELL_KNOWN or address in _IPV4_COMPATIBLE:
        return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return None


def is_own_address(address: str) -> bool:
    """Whether ``address`` is one of this machine's own addresses.

    That is one a socket here can bind to, such as a container's or a pod's
    own address.

    A UDP socket is bound to the address and closed: nothing is sent, and no
    name is resolved. The kernel answers for the network namespace OPAL runs
    in, as it is now. It cannot see an address that forwards to this machine
    from elsewhere (a Kubernetes Service, a load balancer, a port published on
    a Docker host). Where binding to an address that is not the machine's is
    allowed (Linux's ip_nonlocal_bind), every address counts as its own.

    Args:
        address: An IP address, without brackets or a zone.

    Returns:
        True when the bind succeeds; False when the address is not this
        machine's (EADDRNOTAVAIL) or its family has no support here.

    Raises:
        OSError: The bind failed for another reason (no socket could be made,
            say), so whether the address is this machine's is not known.
    """
    family = (
        socket.AF_INET6
        if isinstance(ipaddress.ip_address(address), ipaddress.IPv6Address)
        else socket.AF_INET
    )
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as probe:
            probe.bind((address, 0))
    except OSError as error:
        if error.errno in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
            return False
        raise
    return True
