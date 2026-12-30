from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, FastAPI, Request, Response
import httpx2
from pydantic import ConfigDict, Field, ValidationError, field_serializer
import pytest

from src.core.cache.decorators import cached_route
from src.core.cache.interface import CacheKey, CacheScope
from src.core.cache.memory_cache import InMemoryCache
from src.core.cache.runtime import reset_cache, set_cache
from src.core.cache.serializer import JsonSerializer
from src.core.schemas import Base
from tests.unit.src.core.cache._string_annotated_endpoint import (
    StringAnnotatedSummary,
    read_user as string_annotated_read_user,
)


class Summary(Base):
    name: str


class AliasedSummary(Base):
    model_config = ConfigDict(populate_by_name=True)

    full_name: str = Field(alias="fullName")


def route_key(request: Request) -> CacheKey:
    # Deliberately identity-blind, like the template's own builder: separating
    # callers under PRIVATE is the decorator's job, not the builder's.
    return CacheKey(
        namespace=f"user:{request.path_params['user_id']}", suffix="summary"
    )


async def constant_identity(request: Request) -> str | None:
    return request.headers.get("X-Test-User")


async def unresolved_identity(request: Request) -> str | None:
    return None


@pytest.fixture(autouse=True)
def runtime_cache() -> InMemoryCache:
    cache = InMemoryCache(serializer=JsonSerializer(), default_ttl=60)
    set_cache(cache)
    yield cache
    reset_cache()


def build_app(counter: list[int], scope: CacheScope = CacheScope.PUBLIC) -> FastAPI:
    app = FastAPI()

    @app.get("/users/{user_id}", response_model=Summary)
    @cached_route(
        key_builder=route_key,
        ttl=60,
        scope=scope,
        identity=constant_identity if scope is CacheScope.PRIVATE else None,
    )
    async def read_user(
        user_id: str,
        request: Request,
        response: Response,
    ) -> Summary:
        counter.append(1)
        return Summary(name=f"user-{user_id}")

    return app


def build_identity_aware_app(
    counter: list[int],
    *,
    identity: Callable[[Request], Awaitable[str | None]],
) -> FastAPI:
    app = FastAPI()

    @app.get("/users/{user_id}", response_model=Summary)
    @cached_route(
        key_builder=route_key,
        ttl=60,
        scope=CacheScope.PRIVATE,
        identity=identity,
    )
    async def read_user(
        user_id: str,
        request: Request,
        response: Response,
    ) -> Summary:
        counter.append(1)
        caller = request.headers.get("X-Test-User", "anonymous")
        return Summary(name=f"user-{user_id}-as-{caller}")

    return app


def build_aliased_app(counter: list[int]) -> FastAPI:
    app = FastAPI()

    @app.get("/users/{user_id}", response_model=AliasedSummary)
    @cached_route(key_builder=route_key, ttl=60, scope=CacheScope.PUBLIC)
    async def read_user(
        user_id: str,
        request: Request,
        response: Response,
    ) -> AliasedSummary:
        counter.append(1)
        return AliasedSummary(full_name=f"user-{user_id}")

    return app


async def _client(app: FastAPI) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
    )


async def test_a_body_computed_across_an_invalidation_is_not_stored(
    runtime_cache: InMemoryCache,
) -> None:
    """The endpoint read the old row, the write committed and invalidated, and the
    endpoint then finished: its body must reach its caller and nobody else."""
    app = FastAPI()
    names = iter(["stale", "fresh"])

    @app.get("/users/{user_id}", response_model=Summary)
    @cached_route(key_builder=route_key, ttl=60, scope=CacheScope.PUBLIC)
    async def read_user(user_id: str, request: Request, response: Response) -> Summary:
        name = next(names)
        if name == "stale":
            await runtime_cache.invalidate(f"user:{user_id}")
        return Summary(name=name)

    async with await _client(app) as client:
        first = await client.get("/users/1")
        second = await client.get("/users/1")

    assert first.json() == {"name": "stale"}
    assert second.headers["X-Cache-Status"] == "MISS"
    assert second.json() == {"name": "fresh"}


async def test_a_private_entry_dies_with_the_tag_of_its_key(
    runtime_cache: InMemoryCache,
) -> None:
    """A private entry dropping the tags would survive the bulk invalidation the
    public one answers to."""
    app = FastAPI()
    counter: list[int] = []

    def tagged_key(request: Request) -> CacheKey:
        return CacheKey(namespace="user:1", suffix="summary", tags=("users",))

    @app.get("/me", response_model=Summary)
    @cached_route(
        key_builder=tagged_key,
        ttl=60,
        scope=CacheScope.PRIVATE,
        identity=constant_identity,
    )
    async def read_me(request: Request, response: Response) -> Summary:
        counter.append(1)
        return Summary(name="ada")

    headers = {"X-Test-User": "alice"}
    async with await _client(app) as client:
        await client.get("/me", headers=headers)
        hit = await client.get("/me", headers=headers)
        await runtime_cache.invalidate_tags("users")
        after = await client.get("/me", headers=headers)

    assert hit.headers["X-Cache-Status"] == "HIT"
    assert after.headers["X-Cache-Status"] == "MISS"
    assert len(counter) == 2


async def test_miss_then_hit() -> None:
    counter: list[int] = []
    async with await _client(build_app(counter)) as client:
        first = await client.get("/users/1")
        second = await client.get("/users/1")

    assert first.headers["X-Cache-Status"] == "MISS"
    assert second.headers["X-Cache-Status"] == "HIT"
    assert second.json() == {"name": "user-1"}
    assert len(counter) == 1


async def test_etag_is_stable_across_hits_and_304_matches_last_200() -> None:
    counter: list[int] = []
    async with await _client(build_app(counter)) as client:
        first = await client.get("/users/1")
        second = await client.get("/users/1")
        etag = first.headers["ETag"]
        third = await client.get("/users/1", headers={"If-None-Match": etag})

    assert first.headers["X-Cache-Status"] == "MISS"
    assert second.headers["X-Cache-Status"] == "HIT"
    assert first.headers["ETag"] == second.headers["ETag"]

    assert third.status_code == 304
    assert third.content == b""
    assert third.headers["ETag"] == second.headers["ETag"]
    assert third.headers["Cache-Control"] == second.headers["Cache-Control"]
    assert third.headers["X-Cache-Status"] == second.headers["X-Cache-Status"] == "HIT"


async def test_a_304_keeps_what_a_dependency_wrote_onto_the_response() -> None:
    """FastAPI adds those headers to a body it serializes, never to a response the
    endpoint returns itself."""

    async def refresh_cookies(response: Response) -> None:
        response.set_cookie("first", "1")
        response.set_cookie("second", "2")

    app = FastAPI(dependencies=[Depends(refresh_cookies)])

    @app.get("/users/{user_id}", response_model=Summary)
    @cached_route(key_builder=route_key, ttl=60, scope=CacheScope.PUBLIC)
    async def read_user(user_id: str, request: Request, response: Response) -> Summary:
        return Summary(name=user_id)

    async with await _client(app) as client:
        full = await client.get("/users/1")
        unchanged = await client.get(
            "/users/1", headers={"If-None-Match": full.headers["ETag"]}
        )

    assert unchanged.status_code == 304
    assert len(full.headers.get_list("Set-Cookie")) == 2
    assert unchanged.headers.get_list("Set-Cookie") == full.headers.get_list(
        "Set-Cookie"
    )
    assert unchanged.headers.get_list("ETag") == [full.headers["ETag"]]


@pytest.mark.parametrize("scope", list(CacheScope))
async def test_a_browser_revalidates_every_time_and_varies_on_authorization(
    scope: CacheScope,
) -> None:
    """Under a max-age a browser keeps showing the old body after an invalidation.
    Without Vary it may replay one account's body, or its 304, after a switch to
    another; PRIVATE keeps out shared caches only."""
    headers = {"X-Test-User": "alice"}
    async with await _client(build_app([], scope)) as client:
        full = await client.get("/users/1", headers=headers)
        unchanged = await client.get(
            "/users/1", headers={**headers, "If-None-Match": full.headers["ETag"]}
        )

    assert (full.status_code, unchanged.status_code) == (200, 304)
    for response in (full, unchanged):
        assert response.headers["Cache-Control"] == f"{scope.value}, no-cache"
        assert response.headers["Vary"] == "Authorization"


async def test_a_route_may_let_the_client_skip_revalidation() -> None:
    app = FastAPI()

    @app.get("/users/{user_id}", response_model=Summary)
    @cached_route(
        key_builder=route_key, ttl=60, scope=CacheScope.PUBLIC, client_max_age=15
    )
    async def read_user(user_id: str, request: Request, response: Response) -> Summary:
        return Summary(name="ada")

    async with await _client(app) as client:
        response = await client.get("/users/1")

    assert response.headers["Cache-Control"] == "public, max-age=15"


async def test_a_vary_the_route_already_set_is_kept() -> None:
    def vary_on_language(response: Response) -> None:
        response.headers["Vary"] = "Accept-Language"

    app = FastAPI()

    @app.get(
        "/users/{user_id}",
        response_model=Summary,
        dependencies=[Depends(vary_on_language)],
    )
    @cached_route(key_builder=route_key, ttl=60, scope=CacheScope.PUBLIC)
    async def read_user(user_id: str, request: Request, response: Response) -> Summary:
        return Summary(name="ada")

    async with await _client(app) as client:
        full = await client.get("/users/1")
        unchanged = await client.get(
            "/users/1", headers={"If-None-Match": full.headers["ETag"]}
        )

    for response in (full, unchanged):
        assert response.headers["Vary"] == "Accept-Language, Authorization"


async def test_private_scope_keys_by_identity_when_the_builder_ignores_it() -> None:
    counter: list[int] = []
    app = build_identity_aware_app(counter, identity=constant_identity)
    async with await _client(app) as client:
        alice = await client.get("/users/1", headers={"X-Test-User": "alice"})
        bob = await client.get("/users/1", headers={"X-Test-User": "bob"})
        alice_again = await client.get("/users/1", headers={"X-Test-User": "alice"})
        bob_replaying_alices_etag = await client.get(
            "/users/1",
            headers={"X-Test-User": "bob", "If-None-Match": alice.headers["ETag"]},
        )

    assert bob.headers["X-Cache-Status"] == "MISS"
    assert bob.json() == {"name": "user-1-as-bob"}
    assert bob.headers["ETag"] != alice.headers["ETag"]

    assert alice_again.headers["X-Cache-Status"] == "HIT"
    assert alice_again.json() == alice.json()
    assert len(counter) == 2

    assert bob_replaying_alices_etag.status_code == 200
    assert bob_replaying_alices_etag.json() == {"name": "user-1-as-bob"}


async def test_private_scope_separates_users_and_marks_response_private() -> None:
    counter: list[int] = []
    app = build_identity_aware_app(counter, identity=constant_identity)
    async with await _client(app) as client:
        alice = await client.get("/users/1", headers={"X-Test-User": "alice"})
        bob = await client.get("/users/1", headers={"X-Test-User": "bob"})

    assert alice.headers["Cache-Control"] == "private, no-cache"
    assert alice.headers["X-Cache-Status"] == "MISS"
    assert alice.json() == {"name": "user-1-as-alice"}

    assert bob.headers["X-Cache-Status"] == "MISS"
    assert bob.json() == {"name": "user-1-as-bob"}
    assert bob.json() != alice.json()
    assert len(counter) == 2


async def test_private_scope_bypasses_cache_when_identity_resolves_to_none() -> None:
    counter: list[int] = []
    app = build_identity_aware_app(counter, identity=unresolved_identity)
    async with await _client(app) as client:
        alice = await client.get("/users/1", headers={"X-Test-User": "alice"})
        bob = await client.get("/users/1", headers={"X-Test-User": "bob"})

    assert alice.json() == {"name": "user-1-as-alice"}
    assert bob.json() == {"name": "user-1-as-bob"}
    assert bob.json() != alice.json()
    assert len(counter) == 2

    for response in (alice, bob):
        assert "X-Cache-Status" not in response.headers
        assert "ETag" not in response.headers
        assert "Cache-Control" not in response.headers


async def test_private_scope_without_identity_never_serves_a_304() -> None:
    counter: list[int] = []
    app = build_identity_aware_app(counter, identity=unresolved_identity)
    async with await _client(app) as client:
        first = await client.get("/users/1", headers={"X-Test-User": "alice"})
        replay = await client.get(
            "/users/1",
            headers={"X-Test-User": "alice", "If-None-Match": 'W/"anything"'},
        )

    assert replay.status_code == 200
    assert replay.json() == first.json()


async def test_response_model_with_aliased_field_does_not_500() -> None:
    counter: list[int] = []
    async with await _client(build_aliased_app(counter)) as client:
        first = await client.get("/users/1")
        second = await client.get("/users/1")

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.headers["X-Cache-Status"] == "MISS"
    assert second.headers["X-Cache-Status"] == "HIT"
    assert first.json() == second.json() == {"fullName": "user-1"}
    assert len(counter) == 1


async def test_a_body_stored_by_an_older_release_is_replaced(
    runtime_cache: InMemoryCache,
) -> None:
    """A response model that gained a required field answered 500 to every request
    until the old entry's ttl ran out."""
    counter: list[int] = []
    key = CacheKey(namespace="user:1", suffix="summary")
    await runtime_cache.set_raw(key, '{"nickname": "ada"}')

    async with await _client(build_app(counter)) as client:
        responses = [await client.get("/users/1") for _ in range(3)]

    assert [response.status_code for response in responses] == [200] * 3
    assert [response.headers["X-Cache-Status"] for response in responses] == [
        "MISS",
        "HIT",
        "HIT",
    ]
    assert counter == [1]


async def test_the_etag_follows_the_body_and_not_the_stored_payload() -> None:
    """Both releases store the same payload. A shared ETag would answer 304 to a
    client whose copy still has the old field name."""

    def build(model: type[Base]) -> FastAPI:
        async def read_user(user_id: str, request: Request, response: Response):  # type: ignore[no-untyped-def]
            return model(full_name="ada")

        read_user.__annotations__["return"] = model
        app = FastAPI()
        app.get("/users/{user_id}", response_model=model)(
            cached_route(key_builder=route_key, ttl=60, scope=CacheScope.PUBLIC)(
                read_user
            )
        )
        return app

    class Renamed(Base):
        full_name: str = Field(serialization_alias="name")

    async with await _client(build(AliasedSummary)) as client:
        old = await client.get("/users/1")
    async with await _client(build(Renamed)) as client:
        new = await client.get(
            "/users/1", headers={"If-None-Match": old.headers["ETag"]}
        )

    assert new.headers["X-Cache-Status"] == "HIT"
    assert new.status_code == 200
    assert new.json() == {"name": "ada"}


async def test_a_type_that_rejects_its_own_dump_fails_on_the_first_miss() -> None:
    """Read as a miss each time, it would switch the cache off with no sign of it."""

    class Lossy(Base):
        at: int

        @field_serializer("at")
        def _spell(self, value: int) -> str:
            return f"{value} o'clock"

    app = FastAPI()

    @app.get("/users/{user_id}", response_model=Lossy)
    @cached_route(key_builder=route_key, ttl=60, scope=CacheScope.PUBLIC)
    async def read_user(user_id: str, request: Request, response: Response) -> Lossy:
        return Lossy(at=5)

    async with await _client(app) as client:
        with pytest.raises(ValidationError):
            await client.get("/users/1")


def test_private_scope_without_identity_fails_at_import() -> None:
    with pytest.raises(ValueError, match="identity"):
        cached_route(key_builder=route_key, ttl=60, scope=CacheScope.PRIVATE)


def test_endpoint_without_request_parameter_fails_at_import() -> None:
    decorator = cached_route(key_builder=route_key, ttl=60, scope=CacheScope.PUBLIC)

    with pytest.raises(TypeError, match="Request"):

        @decorator
        async def endpoint(response: Response) -> Summary:
            return Summary(name="ada")


def test_endpoint_without_response_parameter_fails_at_import() -> None:
    decorator = cached_route(key_builder=route_key, ttl=60, scope=CacheScope.PUBLIC)

    with pytest.raises(TypeError, match="Response"):

        @decorator
        async def endpoint(request: Request) -> Summary:
            return Summary(name="ada")


def test_decorated_endpoint_carries_the_cached_route_marker() -> None:
    decorator = cached_route(key_builder=route_key, ttl=60, scope=CacheScope.PUBLIC)

    async def endpoint(request: Request, response: Response) -> Summary:
        return Summary(name="ada")

    decorated = decorator(endpoint)

    assert getattr(decorated, "__cached_route__", False) is True
    assert not hasattr(endpoint, "__cached_route__")


def test_string_forward_ref_request_and_response_are_still_found() -> None:
    decorator = cached_route(key_builder=route_key, ttl=60, scope=CacheScope.PUBLIC)

    decorated = decorator(string_annotated_read_user)

    assert getattr(decorated, "__cached_route__", False) is True


def test_annotated_wrapped_request_and_response_are_still_found() -> None:
    decorator = cached_route(key_builder=route_key, ttl=60, scope=CacheScope.PUBLIC)

    async def endpoint(
        user_id: str,
        request: Annotated[Request, "unused metadata"],
        response: Annotated[Response, "unused metadata"],
    ) -> Summary:
        return Summary(name=f"user-{user_id}")

    decorated = decorator(endpoint)

    assert getattr(decorated, "__cached_route__", False) is True


async def test_string_forward_ref_endpoint_serves_through_a_real_app() -> None:
    app = FastAPI()
    app.get("/users/{user_id}", response_model=StringAnnotatedSummary)(
        cached_route(key_builder=route_key, ttl=60, scope=CacheScope.PUBLIC)(
            string_annotated_read_user
        )
    )

    async with await _client(app) as client:
        response = await client.get("/users/1")

    assert response.status_code == 200
    assert response.json() == {"name": "user-1"}
