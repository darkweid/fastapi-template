from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
import pytest

from src.core.body_limit import BodyLimitMiddleware
from src.core.errors.exceptions import CoreException
from src.core.middleware import (
    DOCS_CONTENT_SECURITY_POLICY,
    DatabaseErrorMiddleware,
    LifespanErrorMiddleware,
    RequestIdMiddleware,
    RequestTimingMiddleware,
    SecurityHeadersMiddleware,
    UnexpectedErrorMiddleware,
)
from src.core.proxy_headers import TrustedProxyHeadersMiddleware
from src.main.config import config
from src.main.presentation import include_exceptions_handlers, include_routers
from src.main.web import get_application
from tests.helpers.limiter import noop_rate_limiter


def test_include_routers_registers_expected_paths() -> None:
    app = FastAPI()
    include_routers(app)

    paths = set(app.openapi()["paths"])

    assert "/v1/users/auth/login" in paths
    assert "/v1/users/auth/register" in paths
    assert "/health/" in paths
    assert "/live/" in paths
    assert "/ready/" in paths


def test_include_exceptions_handlers_registers_handlers() -> None:
    app = FastAPI()
    include_exceptions_handlers(app)

    # Starlette resolves handlers over the exception's MRO, so registering
    # CoreException alone covers every subclass, e.g. UnauthorizedException.
    assert CoreException in app.exception_handlers


def test_get_application_orders_the_middlewares() -> None:
    """Outermost first. An error answer carries the headers, the id and a timing line
    only while the layers that add them stay outside the ones that make it."""
    app = get_application()

    assert [middleware.cls for middleware in app.user_middleware] == [
        CORSMiddleware,
        LifespanErrorMiddleware,
        RequestIdMiddleware,
        SecurityHeadersMiddleware,
        RequestTimingMiddleware,
        UnexpectedErrorMiddleware,
        DatabaseErrorMiddleware,
        TrustedProxyHeadersMiddleware,
        BodyLimitMiddleware,
    ]


@pytest.mark.parametrize("trusted", [True, False])
def test_forwarded_headers_are_read_from_the_configured_proxies_alone(
    trusted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no hop trusted every client has the proxy's address and shares one rate
    limit; with a wrong one trusted a client picks its own."""
    monkeypatch.setattr(config.app, "TRUST_PROXY_HEADERS", trusted)
    monkeypatch.setattr(config.app, "TRUST_PROXY_HOSTS", ["10.9.8.7"])

    hosts = [
        middleware.kwargs["trusted_hosts"]
        for middleware in get_application().user_middleware
        if middleware.cls is TrustedProxyHeadersMiddleware
    ]

    assert hosts == ([["10.9.8.7"]] if trusted else [])


def test_docs_route_uses_docs_friendly_csp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.core.limiter.depends.RateLimiter.__call__",
        noop_rate_limiter,
    )
    client = TestClient(get_application())

    response = client.get(
        "/docs", auth=(config.app.DOCS_USERNAME, config.app.DOCS_PASSWORD)
    )

    assert response.status_code == 200
    assert response.headers["Content-Security-Policy"] == DOCS_CONTENT_SECURITY_POLICY
    assert "cdn.jsdelivr.net" in response.text
    assert "<script>" in response.text


@pytest.mark.asyncio
async def test_a_path_without_its_trailing_slash_is_not_redirected(
    async_client,
) -> None:
    """Starlette builds the slash redirect from the Host header, dropping the
    port nginx listens on: a forged Host turned the API into an open redirect
    (`Host: evil.com` -> `Location: http://evil.com/live/`)."""
    response = await async_client.get("/live", headers={"Host": "evil.com"})

    assert response.status_code == 404
    assert "location" not in response.headers
    assert response.json()["code"] == "not_found"
