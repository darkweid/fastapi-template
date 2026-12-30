from collections.abc import Awaitable, Callable
from functools import wraps
import hashlib
from inspect import signature
from typing import Annotated, Any, TypeVar, get_args, get_origin, get_type_hints

from fastapi import Request, Response, status

from src.core.cache.interface import CacheKey, CacheScope
from src.core.cache.runtime import get_cache_instance
from src.core.cache.serializer import JsonSerializer, type_adapter

R = TypeVar("R")

CACHE_STATUS_HEADER = "X-Cache-Status"
CACHE_CONTROL_HEADER = "Cache-Control"
ETAG_HEADER = "ETag"
IF_NONE_MATCH_HEADER = "If-None-Match"

_serializer = JsonSerializer()


def _return_model(func: Callable[..., Any]) -> Any:
    # Any, not type[Any]: `list[Summary]` and `Summary | None` are not classes.
    hints = get_type_hints(func)
    model = hints.get("return")
    if model is None:
        raise TypeError(
            f"{func.__qualname__} needs a return annotation: the cache decodes "
            "cached payloads into that type."
        )
    # A type the cache cannot store fails the import, not the first request.
    type_adapter(model)
    return model


def cached(
    *,
    key_builder: Callable[..., CacheKey],
    ttl: int,
) -> Callable[[Callable[..., Awaitable[R]]], Callable[..., Awaitable[R]]]:
    """key_builder receives the arguments of the wrapped function, `self` included."""

    def wrapper(func: Callable[..., Awaitable[R]]) -> Callable[..., Awaitable[R]]:
        model = _return_model(func)

        @wraps(func)
        async def inner(*args: Any, **kwargs: Any) -> R:
            cache = get_cache_instance()
            key = key_builder(*args, **kwargs)
            return await cache.get_or_set(
                key,
                lambda: func(*args, **kwargs),
                ttl=ttl,
                model=model,
            )

        return inner

    return wrapper


def _find_parameter(func: Callable[..., Any], annotation: type[Any]) -> str:
    # include_extras keeps Annotated[X, ...]; get_type_hints also resolves the
    # string annotations of `from __future__ import annotations`.
    hints = get_type_hints(func, include_extras=True)
    for name in signature(func).parameters:
        hint = hints.get(name)
        if hint is None:
            continue
        if get_origin(hint) is Annotated:
            hint = get_args(hint)[0]
        if isinstance(hint, type) and issubclass(hint, annotation):
            return name
    raise TypeError(
        f"{func.__qualname__} must declare a parameter annotated as "
        f"{annotation.__name__}: the cache decorator reads it instead of "
        "patching the endpoint signature."
    )


def _build_etag(body: bytes) -> str:
    return f'W/"{hashlib.sha256(body).hexdigest()}"'


def _matches_if_none_match(header: str | None, etag: str) -> bool:
    if header is None:
        return False
    normalized_etag = etag.removeprefix("W/")
    for candidate in header.split(","):
        normalized = candidate.strip().removeprefix("W/")
        if normalized in ("*", normalized_etag):
            return True
    return False


def cached_route(
    *,
    key_builder: Callable[[Request], CacheKey],
    ttl: int,
    scope: CacheScope,
    identity: Callable[[Request], Awaitable[str | None]] | None = None,
    client_max_age: int | None = None,
) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """Cache an endpoint response with ETag and 304 support.

    The endpoint declares request and response itself. A PRIVATE response is keyed
    by the caller's identity, which this decorator appends so that a key_builder
    cannot forget it; a caller `identity` cannot resolve bypasses the cache.

    The client revalidates its copy on every request (`no-cache`). `client_max_age`
    lets it reuse the copy for that many seconds, which no invalidation can cut
    short.

    A hit is decoded into the endpoint's return annotation, which must be the
    route's `response_model`; a payload of another shape is a miss.

    Limitations:
    - `response_model_exclude_unset` and `response_model_exclude_defaults` do not
      work: a cached value reports every field as set.
    - Only the body is cached: a status code or a header the endpoint writes onto
      `response` is lost on a hit.
    """
    if scope is CacheScope.PRIVATE and identity is None:
        raise ValueError("CacheScope.PRIVATE requires an identity callback.")
    freshness = "no-cache" if client_max_age is None else f"max-age={client_max_age}"

    def wrapper(func: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        request_param = _find_parameter(func, Request)
        response_param = _find_parameter(func, Response)
        model = _return_model(func)

        @wraps(func)
        async def inner(*args: Any, **kwargs: Any) -> Any:
            request: Request = kwargs[request_param]
            response: Response = kwargs[response_param]

            identity_id = await identity(request) if identity else None
            if scope is CacheScope.PRIVATE and identity_id is None:
                return await func(*args, **kwargs)

            cache = get_cache_instance()
            key = key_builder(request)
            if scope is CacheScope.PRIVATE:
                key = CacheKey(
                    key.namespace, f"{key.suffix}:{identity_id}", tags=key.tags
                )

            # Before the endpoint reads, so an invalidation while it runs keeps
            # the body it computed out of the cache.
            found = await cache.read_or_reserve(key, model=model)
            value = found.value
            if not found.is_hit:
                raw = _serializer.dumps(await func(*args, **kwargs), model)
                # Decoded like a hit, so both produce an identical body, and a
                # type that cannot read its own dump fails here instead of never
                # hitting.
                value = _serializer.loads(raw, model)
                await cache.set_reserved(key, raw, found.reservation, ttl=ttl)

            # Hashed as sent, not as stored: a renamed alias changes only the
            # body.
            etag = _build_etag(type_adapter(model).dump_json(value, by_alias=True))
            # A proxy, or a browser that switched accounts, must not replay this
            # body to another credential.
            response.headers.add_vary_header("Authorization")
            response.headers.update(
                {
                    CACHE_CONTROL_HEADER: f"{scope.value}, {freshness}",
                    ETAG_HEADER: etag,
                    CACHE_STATUS_HEADER: "HIT" if found.is_hit else "MISS",
                }
            )

            if _matches_if_none_match(request.headers.get(IF_NONE_MATCH_HEADER), etag):
                # FastAPI adds the headers of `response`, a dependency's
                # Set-Cookie among them, only to a body it serializes itself.
                not_modified = Response(status_code=status.HTTP_304_NOT_MODIFIED)
                not_modified.headers.raw.extend(response.headers.raw)
                return not_modified

            return value

        # Lets a test detect @cached_route applied outside @router.get.
        inner.__cached_route__ = True  # type: ignore[attr-defined]

        return inner

    return wrapper
