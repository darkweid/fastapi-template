import ipaddress
import socket

from aiohttp import AddrInfoType

# The only IPv6 range the internet routes.
_GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
# Azure answers its virtual machines on this address, which no registry reserves.
_AZURE_WIRE_SERVER = ipaddress.IPv4Address("168.63.129.16")
# The retired 6to4 relays (RFC 7526), which `is_global` still counts as public.
_6TO4_RELAYS = ipaddress.IPv4Network("192.88.99.0/24")


class NonPublicAddressError(OSError):
    """The connection would leave for an address that is not on the internet."""


def is_public_address(host: str) -> bool:
    """False for anything but the canonical text of a public IP address."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        if address in _NAT64:
            address = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        elif address.ipv4_mapped is not None:
            address = address.ipv4_mapped
    if isinstance(address, ipaddress.IPv6Address):
        return address in _GLOBAL_UNICAST and address.is_global
    return (
        address.is_global
        and not address.is_multicast
        and address != _AZURE_WIRE_SERVER
        and address not in _6TO4_RELAYS
    )


def open_public_socket(addr_info: AddrInfoType) -> socket.socket:
    """Socket factory of a connector.

    aiohttp calls it with each address right before it connects there, a literal
    in the URL and every answer of DNS alike, so no later lookup can change what
    was checked. An address refused here leaves the other answers to be tried.
    """
    family, kind, protocol, _, address = addr_info
    if not is_public_address(str(address[0])):
        raise NonPublicAddressError("not a public address")
    return socket.socket(family=family, type=kind, proto=protocol)
