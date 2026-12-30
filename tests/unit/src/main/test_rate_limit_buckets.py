from collections.abc import Iterator
import inspect
from typing import Annotated, Any, get_args, get_type_hints

from fastapi import Body, FastAPI, routing
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from pydantic import BaseModel
import pytest

from src.core.limiter.depends import RateLimiter
from src.core.schemas import OneTimeToken, Password
from src.main.config import config
from src.user.auth.dependencies import (
    get_session_id_from_refresh_token,
    get_user_id_from_access_token,
)
from src.user.auth.realm import USER_AUTH_REALM


def _rate_limiters(dependant: Dependant) -> list[RateLimiter]:
    found = [dependant.call] if isinstance(dependant.call, RateLimiter) else []
    for child in dependant.dependencies:
        found.extend(_rate_limiters(child))
    return found


def _routes(app: FastAPI) -> Iterator[tuple[str, APIRoute]]:
    # `app.routes` nests included routers behind `_IncludedRouter` wrappers, so a
    # mounted path is only visible through the effective route contexts. See the
    # note in tests/unit/src/user/auth/test_token_transport.py: this traversal
    # helper is a FastAPI internal, and an ImportError after an upgrade means the
    # helper needs replacing, not the assertion.
    for route_context in routing.iter_route_contexts(app.routes):
        route = route_context.original_route
        if isinstance(route, APIRoute) and route_context.path is not None:
            yield route_context.path, route


def _limited_routes(app: FastAPI) -> dict[str, list[RateLimiter]]:
    limited: dict[str, list[RateLimiter]] = {}
    for path, route in _routes(app):
        if limiters := _rate_limiters(route.dependant):
            limited.setdefault(path, []).extend(limiters)
    return limited


# An `Annotated` alias is flattened into whatever wraps it, so a secret is told
# by the alias's own `Field` object.
_SECRET_MARKERS = (*Password.__metadata__, *OneTimeToken.__metadata__)


def _holds_secret(annotation: Any, seen: set[type]) -> bool:
    if any(item in _SECRET_MARKERS for item in getattr(annotation, "__metadata__", ())):
        return True
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if annotation in seen:
            return False
        seen.add(annotation)
        hints = get_type_hints(annotation, include_extras=True).values()
        return any(_holds_secret(hint, seen) for hint in hints)
    return any(_holds_secret(argument, seen) for argument in get_args(annotation))


def _takes_secret(dependant: Dependant) -> bool:
    if dependant.body_params:
        parameters = inspect.signature(dependant.call, eval_str=True).parameters
        if any(
            _holds_secret(parameters[param.name].annotation, set())
            for param in dependant.body_params
        ):
            return True
    return any(_takes_secret(child) for child in dependant.dependencies)


def _unlimited_secret_routes(app: FastAPI) -> set[str]:
    return {
        path
        for path, route in _routes(app)
        if _takes_secret(route.dependant) and not _rate_limiters(route.dependant)
    }


def test_every_route_whose_body_carries_a_secret_is_limited(app: FastAPI) -> None:
    """A password or a one-time token can be guessed wherever it is accepted."""
    assert any(_takes_secret(route.dependant) for _, route in _routes(app))
    assert _unlimited_secret_routes(app) == set()


class _Nested(BaseModel):
    token: OneTimeToken | None = None


class _Outer(BaseModel):
    items: list[_Nested]


def test_an_unlimited_secret_is_found_outside_the_auth_prefix() -> None:
    app = FastAPI()

    @app.post("/nested")
    def nested(data: _Outer) -> None: ...

    @app.post("/bare")
    def bare(password: Annotated[Password, Body()]) -> None: ...

    @app.post("/plain")
    def plain(name: Annotated[str, Body(max_length=128)]) -> None: ...

    assert _unlimited_secret_routes(app) == {"/nested", "/bare"}


def test_every_route_that_takes_a_credential_or_sends_mail_is_limited(
    app: FastAPI,
) -> None:
    """A limiter is one line in a decorator, and nothing else fails without it. A
    route added under the auth prefix is held to the same without being listed."""
    must_be_limited = {
        ("GET", "/docs"),
        ("GET", "/openapi.json"),
        ("GET", "/redoc"),
        ("PATCH", "/v1/users/me/password"),
        ("POST", "/v1/users/auth/login"),
        ("POST", "/v1/users/auth/login/refresh"),
        ("POST", "/v1/users/auth/logout"),
        ("POST", "/v1/users/auth/password/reset"),
        ("POST", "/v1/users/auth/register"),
        ("POST", "/v1/users/auth/verification-email"),
        ("POST", "/v1/users/auth/verify"),
        ("PUT", "/v1/users/auth/password/reset/confirm"),
    }
    limited = set()
    for path, route in _routes(app):
        endpoints = {(method, path) for method in route.methods}
        if path.startswith("/v1/users/auth/"):
            must_be_limited |= endpoints
        if _rate_limiters(route.dependant):
            limited |= endpoints

    assert must_be_limited - limited == set()


@pytest.mark.parametrize(
    ("path", "times", "minutes"),
    [
        ("/v1/users/auth/register", 10, 10),
        (
            "/v1/users/auth/verification-email",
            3,
            config.jwt.VERIFICATION_TOKEN_EXPIRE_MINUTES,
        ),
        ("/docs", 10, 15),
        ("/openapi.json", 10, 15),
        ("/redoc", 10, 15),
    ],
)
def test_a_limit_that_stops_a_script_keeps_its_size(
    app: FastAPI, path: str, times: int, minutes: int
) -> None:
    """Each account made and each mail sent costs something, and the docs password
    has no lockout but this one."""
    [limiter] = _limited_routes(app)[path]

    assert (limiter.times, limiter.milliseconds) == (times, minutes * 60_000)


def test_the_refresh_bound_identifier_is_only_used_where_the_cookie_reaches(
    app,
) -> None:
    """The refresh cookie is path-scoped, so this identifier answers 401 on any
    other route - before the endpoint runs, and for every caller."""
    limited = _limited_routes(app)
    assert limited, "No route is rate limited - the walker would pass vacuously"

    misplaced = [
        path
        for path, limiters in limited.items()
        if any(
            limiter.identifier is get_session_id_from_refresh_token
            for limiter in limiters
        )
        and not path.startswith(USER_AUTH_REALM.refresh_cookie_path)
    ]

    assert (
        not misplaced
    ), f"refresh-bound rate limit outside the cookie's path: {misplaced}"


def test_the_password_change_is_limited_per_user(app) -> None:
    """An authenticated route counts the principal, not the address it came from:
    a household or an office behind one NAT shares a per-IP budget."""
    limited = _limited_routes(app)

    identifiers = {
        limiter.identifier for limiter in limited.get("/v1/users/me/password", [])
    }

    assert identifiers == {get_user_id_from_access_token}
