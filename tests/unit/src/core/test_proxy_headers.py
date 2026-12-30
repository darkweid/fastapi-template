from typing import Any

import pytest

from src.core.proxy_headers import TrustedProxyHeadersMiddleware

TRUSTED_HOSTS = ["127.0.0.1", "10.0.0.0/8", "192.168.0.0/16"]


class ScopeRecorder:
    """Terminal ASGI app that stores the scope it was called with."""

    def __init__(self) -> None:
        self.scope: dict[str, Any] | None = None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        self.scope = scope


async def call_middleware(
    *,
    client: tuple[str, int] | None,
    headers: dict[str, str] | None = None,
    trusted_hosts: list[str] | None = None,
    scheme: str = "http",
    scope_type: str = "http",
) -> dict[str, Any]:
    recorder = ScopeRecorder()
    middleware = TrustedProxyHeadersMiddleware(
        recorder,
        trusted_hosts=TRUSTED_HOSTS if trusted_hosts is None else trusted_hosts,
    )
    scope: dict[str, Any] = {
        "type": scope_type,
        "method": "GET",
        "path": "/",
        "headers": [
            (key.lower().encode(), value.encode())
            for key, value in (headers or {}).items()
        ],
        "client": client,
        "scheme": scheme,
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request"}

    async def send(message: dict[str, Any]) -> None:
        return None

    await middleware(scope, receive, send)
    assert recorder.scope is not None
    return recorder.scope


@pytest.mark.asyncio
async def test_untrusted_peer_keeps_client_and_scheme() -> None:
    scope = await call_middleware(
        client=("203.0.113.7", 40000),
        headers={
            "X-Forwarded-For": "1.2.3.4",
            "X-Forwarded-Proto": "https",
        },
    )

    assert scope["client"] == ("203.0.113.7", 40000)
    assert scope["scheme"] == "http"


@pytest.mark.asyncio
async def test_trusted_peer_takes_rightmost_untrusted_hop() -> None:
    scope = await call_middleware(
        client=("10.0.0.5", 40000),
        headers={"X-Forwarded-For": "198.51.100.9, 172.31.0.1"},
        trusted_hosts=[*TRUSTED_HOSTS, "172.16.0.0/12"],
    )

    assert scope["client"] == ("198.51.100.9", 0)


@pytest.mark.asyncio
async def test_spoofed_left_entries_are_ignored() -> None:
    """
    nginx appends the real peer to the right, so anything the client injects on
    the left must never win.
    """
    scope = await call_middleware(
        client=("10.0.0.5", 40000),
        headers={"X-Forwarded-For": "9.9.9.9, 198.51.100.9"},
    )

    assert scope["client"] == ("198.51.100.9", 0)


@pytest.mark.asyncio
async def test_chain_of_only_trusted_hops_falls_back_to_leftmost() -> None:
    scope = await call_middleware(
        client=("10.0.0.5", 40000),
        headers={"X-Forwarded-For": "192.168.1.10, 10.0.0.9"},
    )

    assert scope["client"] == ("192.168.1.10", 0)


@pytest.mark.asyncio
async def test_malformed_hop_keeps_direct_peer() -> None:
    scope = await call_middleware(
        client=("10.0.0.5", 40000),
        headers={"X-Forwarded-For": "not-an-ip, 10.0.0.9"},
    )

    assert scope["client"] == ("10.0.0.5", 40000)


@pytest.mark.asyncio
async def test_client_written_garbage_left_of_the_chain_is_not_read() -> None:
    """
    nginx appends the peer to whatever the client sent, so a client could void
    the whole chain - and be rate-limited as the proxy - by prepending junk.
    """
    scope = await call_middleware(
        client=("10.0.0.5", 40000),
        headers={"X-Forwarded-For": "garbage, 203.0.113.7"},
    )

    assert scope["client"] == ("203.0.113.7", 0)


@pytest.mark.asyncio
async def test_unparseable_hop_reached_by_the_walk_keeps_direct_peer() -> None:
    scope = await call_middleware(
        client=("10.0.0.5", 40000),
        headers={"X-Forwarded-For": "203.0.113.7, garbage, 10.0.0.2"},
    )

    assert scope["client"] == ("10.0.0.5", 40000)


@pytest.mark.asyncio
async def test_unknown_hop_keeps_direct_peer() -> None:
    scope = await call_middleware(
        client=("10.0.0.5", 40000),
        headers={"X-Forwarded-For": "unknown"},
    )

    assert scope["client"] == ("10.0.0.5", 40000)


@pytest.mark.asyncio
async def test_trusted_peer_without_forwarded_for_keeps_client() -> None:
    scope = await call_middleware(
        client=("10.0.0.5", 40000),
        headers={"X-Forwarded-Proto": "https"},
    )

    assert scope["client"] == ("10.0.0.5", 40000)
    assert scope["scheme"] == "https"


@pytest.mark.asyncio
async def test_wildcard_entry_trusts_nothing() -> None:
    """
    AppConfig rejects "*" outright, so the only way one reaches the middleware
    is a direct instantiation. It must not become a blanket trust: that would
    let the caller hand us their own address.
    """
    scope = await call_middleware(
        client=("203.0.113.7", 40000),
        headers={"X-Forwarded-For": "9.9.9.9, 198.51.100.9"},
        trusted_hosts=["*"],
    )

    assert scope["client"] == ("203.0.113.7", 40000)


@pytest.mark.asyncio
async def test_ipv6_hop_is_accepted() -> None:
    scope = await call_middleware(
        client=("10.0.0.5", 40000),
        headers={"X-Forwarded-For": "2001:db8::1, 10.0.0.9"},
    )

    assert scope["client"] == ("2001:db8::1", 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("forwarded_for", "expected"),
    [
        pytest.param("198.51.100.9:44321, 10.0.0.9", "198.51.100.9", id="ipv4-port"),
        pytest.param(
            "[2001:db8::1]:443, 10.0.0.9", "2001:db8::1", id="bracketed-ipv6-port"
        ),
        pytest.param("[2001:db8::1], 10.0.0.9", "2001:db8::1", id="bracketed-ipv6"),
        pytest.param("2001:DB8::1, 10.0.0.9", "2001:db8::1", id="ipv6-case"),
        pytest.param(
            "[::ffff:198.51.100.9]:443, ::ffff:10.0.0.9",
            "198.51.100.9",
            id="ipv4-mapped",
        ),
        pytest.param(
            "198.51.100.9, 10.0.0.9:443", "198.51.100.9", id="trusted-hop-port"
        ),
    ],
)
async def test_hop_shapes_collapse_onto_one_address(
    forwarded_for: str, expected: str
) -> None:
    """
    Proxies write the same client in several shapes. All of them have to land on
    one address, or one caller occupies several rate-limit buckets.
    """
    scope = await call_middleware(
        client=("10.0.0.5", 40000),
        headers={"X-Forwarded-For": forwarded_for},
    )

    assert scope["client"] == (expected, 0)


@pytest.mark.asyncio
async def test_repeated_forwarded_for_headers_are_read_in_order() -> None:
    """
    A proxy that appends its hop as a second header line, rather than extending
    the first, must still win over what the client sent.
    """
    recorder = ScopeRecorder()
    middleware = TrustedProxyHeadersMiddleware(recorder, trusted_hosts=TRUSTED_HOSTS)
    scope: dict[str, Any] = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [
            (b"x-forwarded-for", b"9.9.9.9"),
            (b"x-forwarded-for", b"198.51.100.9"),
        ],
        "client": ("10.0.0.5", 40000),
        "scheme": "http",
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request"}

    async def send(message: dict[str, Any]) -> None:
        return None

    await middleware(scope, receive, send)

    assert recorder.scope is not None
    assert recorder.scope["client"] == ("198.51.100.9", 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "forwarded_proto",
    [
        pytest.param("evil scheme", id="not-a-scheme"),
        pytest.param("javascript", id="javascript"),
        pytest.param("", id="empty"),
    ],
)
async def test_unknown_forwarded_scheme_is_ignored(forwarded_proto: str) -> None:
    scope = await call_middleware(
        client=("10.0.0.5", 40000),
        headers={"X-Forwarded-Proto": forwarded_proto},
    )

    assert scope["scheme"] == "http"


@pytest.mark.asyncio
async def test_forwarded_scheme_is_normalized() -> None:
    scope = await call_middleware(
        client=("10.0.0.5", 40000),
        headers={"X-Forwarded-Proto": "HTTPS, http"},
    )

    assert scope["scheme"] == "https"


@pytest.mark.asyncio
async def test_missing_client_is_left_alone() -> None:
    scope = await call_middleware(
        client=None,
        headers={"X-Forwarded-For": "9.9.9.9"},
    )

    assert scope["client"] is None


@pytest.mark.asyncio
async def test_non_http_scope_passes_through() -> None:
    recorder = ScopeRecorder()
    middleware = TrustedProxyHeadersMiddleware(recorder, trusted_hosts=TRUSTED_HOSTS)
    scope: dict[str, Any] = {"type": "lifespan"}

    async def receive() -> dict[str, Any]:
        return {"type": "lifespan.startup"}

    async def send(message: dict[str, Any]) -> None:
        return None

    await middleware(scope, receive, send)

    assert recorder.scope is scope


@pytest.mark.parametrize(
    "entry", ["0.0.0.0/0", "::/0", "128.0.0.0/1", "10.0.0.0/7", "2001::/31"]
)
def test_middleware_refuses_a_range_wide_enough_to_trust_any_caller(
    entry: str,
) -> None:
    """`0.0.0.0/0` is the rejected "*" spelled as a range: every hop in the
    chain would be trusted and the caller would pick their own address."""
    with pytest.raises(ValueError, match=entry.replace(".", r"\.")):
        TrustedProxyHeadersMiddleware(ScopeRecorder(), trusted_hosts=[entry])


@pytest.mark.parametrize("entry", ["10.0.0.0/8", "2001:db8::/32", "::1", "proxy"])
def test_middleware_accepts_ranges_at_the_prefix_floor(entry: str) -> None:
    TrustedProxyHeadersMiddleware(ScopeRecorder(), trusted_hosts=[entry])


@pytest.mark.asyncio
async def test_an_ipv4_mapped_peer_is_matched_as_ipv4() -> None:
    """A server that listens on `::` names its IPv4 proxy `::ffff:10.0.0.5`; not
    recognized, it became the client of every request behind it."""
    scope = await call_middleware(
        client=("::ffff:10.0.0.5", 40000), headers={"X-Forwarded-For": "198.51.100.9"}
    )

    assert scope["client"] == ("198.51.100.9", 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(("forwarded", "expected"), [("https", "wss"), ("http", "ws")])
async def test_a_websocket_gets_its_client_and_scheme_from_the_proxy(
    forwarded: str, expected: str
) -> None:
    scope = await call_middleware(
        client=("10.0.0.5", 40000),
        headers={"X-Forwarded-For": "198.51.100.9", "X-Forwarded-Proto": forwarded},
        scope_type="websocket",
    )

    assert (scope["client"], scope["scheme"]) == (("198.51.100.9", 0), expected)
