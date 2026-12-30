from collections.abc import Sequence
from ipaddress import (
    IPv4Network,
    IPv6Network,
    ip_network,
)

from starlette.types import ASGIApp, Receive, Scope, Send

from src.core.request_ip import parse_ip

TrustedNetwork = IPv4Network | IPv6Network

# Anything else would end up in the Location header of a redirect.
ALLOWED_FORWARDED_SCHEMES = frozenset({"http", "https", "ws", "wss"})

# A wider range trusts nearly every hop, as "*" does; no real proxy fleet needs
# more in one entry.
MIN_TRUSTED_IPV4_PREFIX = 8
MIN_TRUSTED_IPV6_PREFIX = 32

_IPV4_MAPPED = IPv6Network("::ffff:0:0/96")


def too_wide_trusted_networks(values: Sequence[str]) -> list[str]:
    """Entries naming a network wider than the prefix floor, as written."""
    too_wide: list[str] = []
    for raw_value in values:
        value = raw_value.strip()
        try:
            network = ip_network(value, strict=False)
        except ValueError:
            continue
        floor = (
            MIN_TRUSTED_IPV4_PREFIX if network.version == 4 else MIN_TRUSTED_IPV6_PREFIX
        )
        if network.prefixlen < floor:
            too_wide.append(value)
    return too_wide


def _can_match_a_hop(value: str) -> bool:
    try:
        network = ip_network(value.strip(), strict=False)
    except ValueError:
        return False
    return isinstance(network, IPv4Network) or not network.subnet_of(_IPV4_MAPPED)


def unmatchable_trusted_hosts(values: Sequence[str]) -> list[int]:
    """Positions, from 1, of the entries no hop can equal: a name, a typo, or an
    IPv4-mapped IPv6 range, since a mapped peer is compared as IPv4."""
    return [
        position
        for position, value in enumerate(values, start=1)
        if not _can_match_a_hop(value)
    ]


def _normalize_trusted_hosts(
    values: Sequence[str],
) -> tuple[list[TrustedNetwork], set[str]]:
    """Split the configured entries into networks and non-address literals.

    No wildcard, spelled "*" or as a too wide range: trusting every hop leaves no
    honest end of the chain, so a caller could pick their own address. "*" ends up
    as a literal no hop can match.
    """
    if too_wide := too_wide_trusted_networks(values):
        raise ValueError(
            f"Trusted proxy ranges wider than /{MIN_TRUSTED_IPV4_PREFIX} (IPv4) "
            f"or /{MIN_TRUSTED_IPV6_PREFIX} (IPv6): {', '.join(too_wide)}"
        )
    networks: list[TrustedNetwork] = []
    literals: set[str] = set()

    for raw_value in values:
        value = raw_value.strip()
        if not value:
            continue
        try:
            networks.append(ip_network(value, strict=False))
            continue
        except ValueError:
            literals.add(value)

    return networks, literals


def _is_trusted_host(
    client_host: str,
    networks: Sequence[TrustedNetwork],
    literals: set[str],
) -> bool:
    if client_host in literals:
        return True
    address = parse_ip(client_host)
    return address is not None and any(address in network for network in networks)


def parse_forwarded_hop(value: str) -> str | None:
    """One forwarded-chain entry as a normalized IP address, or None.

    A bare address, `address:port` and a bracketed IPv6 must collapse onto one
    string, or one client gets several rate-limit buckets.
    """
    host = value.strip()
    if not host:
        return None

    if host.startswith("["):
        closing = host.find("]")
        if closing == -1:
            return None
        host = host[1:closing]
    elif host.count(":") == 1:
        # A bare IPv6 address has more than one colon, so a single one is a port
        # separator.
        host = host.split(":", 1)[0]

    address = parse_ip(host)
    return None if address is None else str(address)


def _get_header_value(
    headers: Sequence[tuple[bytes, bytes]], name: bytes
) -> str | None:
    """Every occurrence of a header, joined in the order received: some proxies append
    their hop as a new line, so the first line alone may be all the client's."""
    values = [value.decode("latin-1") for key, value in headers if key == name]
    if not values:
        return None
    return ",".join(values)


class TrustedProxyHeadersMiddleware:
    """The only code that trusts `X-Forwarded-*`, and only from a proxy in
    `TRUST_PROXY_HOSTS`: everything downstream reads `scope["client"]`."""

    def __init__(self, app: ASGIApp, trusted_hosts: list[str]) -> None:
        self.app = app
        self._trusted_networks, self._trusted_literals = _normalize_trusted_hosts(
            trusted_hosts
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return

        client: tuple[str, int] | None = scope.get("client")
        if client and self._is_trusted(client[0]):
            headers = scope.get("headers") or []
            forwarded_proto = _get_header_value(headers, b"x-forwarded-proto")
            if forwarded_proto:
                scheme = forwarded_proto.split(",")[0].strip().lower()
                if scheme in ALLOWED_FORWARDED_SCHEMES:
                    # A proxy names the scheme of the page, `https`, for a
                    # WebSocket as well.
                    scope["scheme"] = (
                        scheme.replace("http", "ws")
                        if scope["type"] == "websocket"
                        else scheme
                    )

            forwarded_for = _get_header_value(headers, b"x-forwarded-for")
            if forwarded_for:
                resolved = self._resolve_client_host(forwarded_for)
                if resolved:
                    # The peer port belongs to the proxy connection.
                    scope["client"] = (resolved, 0)

        await self.app(scope, receive, send)

    def _is_trusted(self, host: str) -> bool:
        return _is_trusted_host(
            host,
            networks=self._trusted_networks,
            literals=self._trusted_literals,
        )

    def _resolve_client_host(self, forwarded_for: str) -> str | None:
        """Walk the forwarded chain right to left, dropping trusted hops.

        Only the right end is written by our own proxy, so what lies left of the
        first untrusted hop is never parsed. None when a hop the walk does reach is
        unparseable, which leaves the direct peer in place: a shared bucket is safe,
        a forged one is not.
        """
        raw_hops = [hop for hop in forwarded_for.split(",") if hop.strip()]
        leftmost: str | None = None
        for raw_hop in reversed(raw_hops):
            hop = parse_forwarded_hop(raw_hop)
            if hop is None:
                return None
            if not self._is_trusted(hop):
                return hop
            leftmost = hop

        # Every hop is trusted: the client itself sits inside the trusted range.
        return leftmost
