from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
import socket
import ssl
from typing import Any

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from src.core.http import public_address
from src.core.http.client import HttpClient
from src.core.http.errors import HttpTransportError
from src.core.http.public_address import is_public_address
from src.core.http.retry import RETRY_CONNECT_ONLY

NAME = "hooks.example"
Resolve = Callable[..., None]


@pytest.mark.parametrize(
    "host",
    [
        "93.184.215.14",
        "2606:2800:21f:cb07:6820:80da:af6b:8b2c",
        "::ffff:93.184.215.14",
        "64:ff9b::93.184.215.14",
    ],
)
def test_a_public_address_is_allowed(host: str) -> None:
    assert is_public_address(host)


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "0.0.0.0",
        "10.0.0.1",
        "172.31.0.1",
        "192.168.1.1",
        "100.64.0.1",
        "100.100.100.200",
        "169.254.169.254",
        "192.0.0.192",
        "168.63.129.16",
        "192.88.99.1",
        "::ffff:192.88.99.1",
        "198.18.0.1",
        "224.0.1.1",
        "255.255.255.255",
        "::",
        "::1",
        "::127.0.0.1",
        "::ffff:127.0.0.1",
        "::ffff:a9fe:a9fe",
        "::ffff:168.63.129.16",
        "::ffff:0:127.0.0.1",
        "64:ff9b::10.0.0.1",
        "64:ff9b::a9fe:a9fe",
        "64:ff9b:1::1",
        "2002:7f00:1::",
        "2001:0:7f00:1::",
        "fd00:ec2::254",
        "fe80::1",
        "fe80::1%lo0",
        "::1%lo0",
        "fec0::1",
        "ff02::1",
        "ff0e::1",
        "2130706433",
        "0x7f000001",
        "0177.0.0.1",
        "127.1",
        "hooks.example",
        "",
    ],
)
def test_any_other_address_is_refused(host: str) -> None:
    assert not is_public_address(host)


async def answer(request: web.Request) -> web.Response:
    return web.Response(text=request.headers["Host"])


@asynccontextmanager
async def serve(**kwargs: Any) -> AsyncIterator[int]:
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", answer)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server(**kwargs)
    try:
        assert server.port is not None
        yield server.port
    finally:
        await server.close()


@pytest.fixture
def resolves_to(monkeypatch: pytest.MonkeyPatch) -> Resolve:
    def answers(*addresses: str) -> None:
        async def resolve(
            self: object, host: str, port: int = 0, family: int = 0
        ) -> list[dict[str, Any]]:
            assert host == NAME
            return [
                {
                    "hostname": host,
                    "host": address,
                    "port": port,
                    "family": socket.AF_INET6 if ":" in address else socket.AF_INET,
                    "proto": 0,
                    "flags": 0,
                }
                for address in addresses
            ]

        monkeypatch.setattr(aiohttp.DefaultResolver, "resolve", resolve)

    return answers


@pytest.fixture
def loopback_counts_as_public(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Lets a local server stand in for a public one; lists what was checked."""
    checked: list[str] = []

    def check(host: str) -> bool:
        checked.append(host)
        return host == "127.0.0.1"

    monkeypatch.setattr(public_address, "is_public_address", check)
    return checked


def guarded(base_url: str, **kwargs: Any) -> HttpClient:
    return HttpClient(
        name="hooks",
        base_url=base_url,
        user_agent="tests/1",
        public_addresses_only=True,
        **kwargs,
    )


async def refusal(call: Awaitable[object]) -> HttpTransportError:
    with pytest.raises(HttpTransportError) as caught:
        await call
    return caught.value


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "0x7f000001", "2130706433", "0177.0.0.1", "127.1", "localhost"],
)
async def test_a_url_of_this_machine_is_refused_in_every_spelling(host: str) -> None:
    async with serve() as port:
        client = guarded(f"http://{host}:{port}")

        error = await refusal(client.request("GET", "/", operation="hook.send"))

    assert (error.request_sent, error.transient) == (False, False)


@pytest.mark.parametrize("host", ["[::1]", "[::ffff:127.0.0.1]", "[fe80::1%25lo0]"])
async def test_an_ipv6_literal_is_refused(host: str) -> None:
    client = guarded(f"http://{host}:1")

    error = await refusal(client.request("GET", "/", operation="hook.send"))

    assert "NonPublicAddress" in error.reason


async def test_a_refusal_names_the_host_and_not_the_address(
    resolves_to: Resolve,
) -> None:
    """The error may reach the user who supplied the URL."""
    resolves_to("10.1.2.3", "10.1.2.4", "fd00::7")
    pauses: list[float] = []

    async def pause(delay: float) -> None:
        pauses.append(delay)

    client = guarded(f"http://{NAME}", retry=RETRY_CONNECT_ONLY, sleep=pause)

    error = await refusal(client.request("GET", "/", operation="hook.send"))

    assert str(error) == f"hook.send: NonPublicAddress host={NAME}"
    assert (error.request_sent, error.transient) == (False, False)
    assert pauses == []


async def test_a_websocket_is_held_to_the_same_check(resolves_to: Resolve) -> None:
    resolves_to("169.254.169.254")

    error = await refusal(
        guarded(f"http://{NAME}").ws_connect("/", operation="hook.listen")
    )

    assert str(error) == f"hook.listen: NonPublicAddress host={NAME}"


async def test_only_a_checked_answer_is_connected_to(
    resolves_to: Resolve, loopback_counts_as_public: list[str]
) -> None:
    resolves_to("10.1.2.3", "127.0.0.1")
    async with serve() as port:
        response = await guarded(f"http://{NAME}:{port}").request(
            "GET", "/", operation="hook.send"
        )

    assert response.text() == f"{NAME}:{port}"
    assert loopback_counts_as_public == ["10.1.2.3", "127.0.0.1"]


async def test_a_second_connection_is_checked_again(
    resolves_to: Resolve, loopback_counts_as_public: list[str]
) -> None:
    """DNS may answer a public address first and an internal one a second later."""
    resolves_to("127.0.0.1")
    async with serve() as port:
        client = guarded(f"http://{NAME}:{port}")
        await client.request("GET", "/", operation="hook.send")
        await client.aclose()
        resolves_to("10.1.2.3")

        error = await refusal(client.request("GET", "/", operation="hook.send"))

    assert "NonPublicAddress" in error.reason


async def test_tls_asks_for_the_name_and_not_the_address(
    resolves_to: Resolve,
    loopback_counts_as_public: list[str],
) -> None:
    resolves_to("127.0.0.1")
    asked: list[str | None] = []
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.sni_callback = lambda _socket, name, _context: asked.append(name)
    async with serve(ssl=context) as port:
        await refusal(
            guarded(f"https://{NAME}:{port}").request("GET", "/", operation="hook.send")
        )

    assert asked == [NAME]


@pytest.mark.parametrize("scheme", ["http", "https"])
async def test_a_proxy_of_the_environment_is_not_used(
    scheme: str,
    resolves_to: Resolve,
    loopback_counts_as_public: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The proxy would connect to the internal address in place of the client."""
    resolves_to("10.1.2.3")
    async with serve() as port:
        for variable in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            monkeypatch.setenv(variable, f"http://127.0.0.1:{port}")

        error = await refusal(
            guarded(f"{scheme}://{NAME}").request("GET", "/", operation="hook.send")
        )

    assert "NonPublicAddress" in error.reason


async def test_an_integration_inside_the_network_needs_no_permission() -> None:
    async with serve() as port:
        client = HttpClient(
            name="internal",
            base_url=f"http://127.0.0.1:{port}",
            user_agent="tests/1",
        )

        assert (await client.request("GET", "/", operation="internal.get")).ok
