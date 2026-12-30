from ipaddress import IPv4Address, IPv6Address, ip_address

from fastapi import Request


def parse_ip(value: str) -> IPv4Address | IPv6Address | None:
    """
    One address for every spelling of it, None for anything else.

    A dual-stack socket names an IPv4 peer `::ffff:a.b.c.d`, which is that IPv4
    address here. A zone (`fe80::1%eth0`) is dropped: it names an interface of
    this host, and an `INET` column refuses it.
    """
    try:
        address = ip_address(value)
    except ValueError:
        return None
    if isinstance(address, IPv4Address):
        return address
    return address.ipv4_mapped or IPv6Address(int(address))


def get_client_ip(request: Request) -> str | None:
    """The peer address as the proxy middleware left it, or None.

    Never reads `X-Forwarded-For`: `TrustedProxyHeadersMiddleware` is the only
    code allowed to trust that header, and it has already rewritten
    `scope["client"]` by the time a dependency runs.

    Validated through `parse_ip`, so callers that must hand the value to
    something typed - an `INET` column, an allowlist check - get either a
    normalized address or nothing, never an arbitrary string. An ASGI server
    is free to put a hostname or a unix socket path in `scope["client"]`.
    """
    if request.client is None:
        return None
    address = parse_ip(request.client.host)
    return None if address is None else str(address)
