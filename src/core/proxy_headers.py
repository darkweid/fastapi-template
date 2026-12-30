from collections.abc import Sequence
from ipaddress import (
    IPv4Network,
    IPv6Network,
    ip_network,
)

from starlette.types import ASGIApp, Receive, Scope, Send

from src.core.request_ip import parse_ip

TrustedNetwork = IPv4Network | IPv6Network

# Schemes a forwarding proxy may legitimately report. Anything else would end up
# in scope["scheme"] and from there in redirect Location headers.
ALLOWED_FORWARDED_SCHEMES = frozenset({"http", "https", "ws", "wss"})

# The widest range a proxy list may name. `0.0.0.0/0` or `::/0` trusts every
# hop just as "*" does, and a /1 or a /4 is the same hole with a smaller sign
# on it; no real proxy fleet, CDN edge list included, needs more than a /8 of
# IPv4 or a /32 of IPv6 in one entry.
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
    """
    Positions, from 1, of the entries no hop can equal: a name, a typo, or an
    IPv4-mapped IPv6 range, since a mapped peer is compared as the IPv4 address
    it is.
    """
    return [
        position
        for position, value in enumerate(values, start=1)
        if not _can_match_a_hop(value)
    ]


def _normalize_trusted_hosts(
    values: Sequence[str],
) -> tuple[list[TrustedNetwork], set[str]]:
    """
    Split the configured entries into networks and non-address literals.

    There is deliberately no wildcard: trusting every hop leaves no honest end
    of the forwarded chain to start from, so the caller would be free to pick
    their own address. `AppConfig` rejects "*" outright, and anything that
    reaches here and is not an address ends up as a literal that no real hop
    can match - fail-closed either way. A network wider than the prefix floor
    is the same wildcard spelled as a range, so it raises here as well as in
    `AppConfig`.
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
    """
    Turn one forwarded-chain entry into a normalized IP address.

    Proxies write hops in several shapes - a bare address, `address:port`, and
    IPv6 either bare or bracketed with an optional port. All of them have to
    collapse onto the same string, or the same client lands in two different
    rate-limit buckets depending on which proxy wrote the entry. Returns None
    for anything that is not an address, `unknown` and obfuscated ids included.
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
        # A bare IPv6 address always carries more than one colon, so a single
        # one can only be the port separator of an IPv4 entry.
        host = host.split(":", 1)[0]

    address = parse_ip(host)
    return None if address is None else str(address)


def _get_header_value(
    headers: Sequence[tuple[bytes, bytes]], name: bytes
) -> str | None:
    """
    Join every occurrence of a header in the order it was received.

    HTTP allows one header to arrive as several field lines, and some proxies
    (HAProxy's `option forwardfor`, a few ingress controllers) append their hop
    as a new line instead of extending the existing one. Reading only the first
    line would hand us a chain the client wrote in full.
    """
    values = [value.decode("latin-1") for key, value in headers if key == name]
    if not values:
        return None
    return ",".join(values)


class TrustedProxyHeadersMiddleware:
    """
    Single source of truth for what the client address and scheme really are.

    Everything downstream — the rate limiter above all — reads `scope["client"]`
    and trusts it, so the forwarded chain is resolved exactly once, here, and
    only for a request that arrived from a proxy listed in `TRUST_PROXY_HOSTS`.
    """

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
                    # Port 0: the peer port belongs to the proxy connection and
                    # pairing it with the client address would invent an
                    # endpoint that never existed.
                    scope["client"] = (resolved, 0)

        await self.app(scope, receive, send)

    def _is_trusted(self, host: str) -> bool:
        return _is_trusted_host(
            host,
            networks=self._trusted_networks,
            literals=self._trusted_literals,
        )

    def _resolve_client_host(self, forwarded_for: str) -> str | None:
        """
        Walk the forwarded chain right to left, dropping trusted hops.

        The rightmost entry is the one our own proxy appended, so it is the only
        end of the chain a client cannot write. Anything left of the first
        untrusted hop is attacker-controlled and is never parsed, so garbage the
        client prepends cannot void the chain. Returns None when a hop the walk
        does reach is unparseable or the chain is empty, which leaves the direct
        peer in place - a shared bucket is a safe failure, a forged one is not.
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
