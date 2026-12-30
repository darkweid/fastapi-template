from ipaddress import IPv4Address, IPv6Address, ip_address

from fastapi import Request


def parse_ip(value: str) -> IPv4Address | IPv6Address | None:
    """One address for every spelling of it, None for anything else.

    A dual-stack socket names an IPv4 peer `::ffff:a.b.c.d`: that is the IPv4
    address here. A zone (`fe80::1%eth0`) is dropped: an `INET` column refuses it.
    """
    try:
        address = ip_address(value)
    except ValueError:
        return None
    if isinstance(address, IPv4Address):
        return address
    return address.ipv4_mapped or IPv6Address(int(address))


def get_client_ip(request: Request) -> str | None:
    """The peer address as `TrustedProxyHeadersMiddleware` left it, normalized.

    None when the server put a host name or a socket path there.
    """
    if request.client is None:
        return None
    address = parse_ip(request.client.host)
    return None if address is None else str(address)
