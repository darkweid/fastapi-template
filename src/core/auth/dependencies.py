"""`build_realm_auth`: the FastAPI dependency set of one authentication realm."""

from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Annotated, Any, Generic, TypeVar

from fastapi import Depends, Request, Security
from fastapi.security.api_key import APIKeyHeader
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.auth.cookies import CSRF_HEADER_NAME, TokenCookieResponder
from src.core.auth.credentials import (
    RefreshCredentials,
    SessionIdentity,
    decode_logout_identity,
    read_refresh_credentials,
    verify_jti,
)
from src.core.auth.errors import RefreshTokenReuseError
from src.core.auth.jwt_payload_schema import JWTPayload
from src.core.auth.realm import AuthRealm
from src.core.auth.reuse import RefreshReuseCallback, report_refresh_reuse
from src.core.auth.token_transport import TokenTransport, get_token_transport
from src.core.database.base import Base
from src.core.database.detached import detached_read
from src.core.database.repositories import BaseRepository
from src.core.database.session import get_session
from src.core.errors.exceptions import UnauthorizedException
from src.core.redis.dependencies import get_redis_client
from src.core.request_ip import get_client_ip
from src.main.config import Config, get_settings

PrincipalT = TypeVar("PrincipalT", bound=Base)


@dataclass(frozen=True, slots=True)
class Authenticated(Generic[PrincipalT]):
    principal: PrincipalT
    session_id: str


@dataclass(frozen=True, slots=True)
class RealmAuth(Generic[PrincipalT]):
    realm: AuthRealm
    cookie_responder: Callable[..., TokenCookieResponder]
    refresh_credentials: Callable[..., Coroutine[Any, Any, RefreshCredentials]]
    refresh_transport: Callable[..., Coroutine[Any, Any, TokenTransport]]
    verify_csrf: Callable[..., Coroutine[Any, Any, None]]
    authenticate: Callable[..., Coroutine[Any, Any, Authenticated[PrincipalT]]]
    current_principal: Callable[..., Coroutine[Any, Any, PrincipalT]]
    current_principal_with_session: Callable[
        ..., Coroutine[Any, Any, Authenticated[PrincipalT]]
    ]
    authenticated_principal: Callable[..., Coroutine[Any, Any, PrincipalT]]
    logout_identity: Callable[..., Coroutine[Any, Any, SessionIdentity | None]]
    access_by_refresh: Callable[..., Coroutine[Any, Any, tuple[PrincipalT, JWTPayload]]]
    session_id_from_refresh_token: Callable[..., Coroutine[Any, Any, str]]
    principal_id_from_access_token: Callable[..., Coroutine[Any, Any, str]]


async def load_principal(
    session: AsyncSession,
    repository: BaseRepository[PrincipalT],
    subject_id: str,
) -> PrincipalT | None:
    """Load a principal as a detached snapshot; `detached_read` says why."""
    async with detached_read(session) as read:
        principal = await repository.get_single(session, id=subject_id)
        read.detach(principal)
    return principal


def build_realm_auth(
    *,
    realm: AuthRealm,
    principal_type: type[PrincipalT],
    repository_factory: Callable[[], BaseRepository[PrincipalT]],
    admission: Callable[[PrincipalT], None],
    on_refresh_reuse: RefreshReuseCallback | None = None,
) -> RealmAuth[PrincipalT]:
    """Build every request-scoped auth dependency of one realm.

    `principal_type` only pins PrincipalT for the type checker. `on_refresh_reuse`
    is awaited before the 401 when one of these dependencies ended a session over a
    reused refresh token; rotation detects reuse too, so `RefreshAccessUseCase`
    takes it as well.
    """
    access_header = APIKeyHeader(
        name="Authorization", scheme_name=f"{realm.name}-access-token"
    )
    # auto_error=False: a browser authenticates with the refresh cookie and
    # sends no Authorization header.
    refresh_header = APIKeyHeader(
        name="Authorization",
        scheme_name=f"{realm.name}-refresh-token",
        auto_error=False,
    )
    # auto_error=False: logout without credentials still clears the auth
    # cookies.
    logout_header = APIKeyHeader(
        name="Authorization",
        scheme_name=f"{realm.name}-logout-token",
        auto_error=False,
    )
    credentials_error = "Could not validate credentials"

    async def verify_token(
        request: Request, token: str, redis_client: Redis
    ) -> JWTPayload:
        try:
            return await verify_jti(token, redis_client, realm)
        except RefreshTokenReuseError as error:
            await report_refresh_reuse(on_refresh_reuse, error, get_client_ip(request))
            raise

    def cookie_responder(
        settings: Annotated[Config, Depends(get_settings)],
    ) -> TokenCookieResponder:
        return TokenCookieResponder(realm=realm, cookie_config=settings.cookie)

    async def refresh_credentials(
        request: Request,
        header_token: Annotated[str | None, Security(refresh_header)] = None,
    ) -> RefreshCredentials:
        """`header_token` only keeps the security scheme in the OpenAPI document; the
        lookup goes through read_refresh_credentials."""
        credentials = read_refresh_credentials(request, realm)
        if credentials is None:
            raise UnauthorizedException(credentials_error)
        return credentials

    async def refresh_transport(
        credentials: Annotated[RefreshCredentials, Depends(refresh_credentials)],
        requested: Annotated[TokenTransport, Depends(get_token_transport)],
    ) -> TokenTransport:
        """COOKIE for a token that came in one.

        A script on the page can send the cookie and the CSRF token; a body answer
        would hand it the refresh token that httponly keeps from it.
        """
        return TokenTransport.COOKIE if credentials.from_cookie else requested

    async def verify_csrf(
        request: Request,
        credentials: Annotated[RefreshCredentials, Depends(refresh_credentials)],
        responder: Annotated[TokenCookieResponder, Depends(cookie_responder)],
    ) -> None:
        """Enforce the CSRF check for a refresh token from the cookie.

        Browsers do not attach the Authorization header cross-site, so a token that
        came in it needs no check.
        """
        if not credentials.from_cookie:
            return
        responder.verify_csrf(credentials.token, request.headers.get(CSRF_HEADER_NAME))

    async def authenticate(
        request: Request,
        token: Annotated[str, Security(access_header)],
        session: Annotated[AsyncSession, Depends(get_session)],
        redis_client: Annotated[Redis, Depends(get_redis_client)],
    ) -> Authenticated[PrincipalT]:
        """Resolve the access token to a principal, WITHOUT the admission gate."""
        payload = await verify_token(request, token, redis_client)
        try:
            subject_id = payload["sub"]
            mode = payload["mode"]
            session_id = payload["session_id"]
        except KeyError:
            raise UnauthorizedException(credentials_error) from None
        if mode != "access_token":
            raise UnauthorizedException(credentials_error)

        principal = await load_principal(session, repository_factory(), subject_id)
        if not principal:
            raise UnauthorizedException(credentials_error)

        return Authenticated(principal=principal, session_id=session_id)

    async def current_principal_with_session(
        authenticated: Annotated[Authenticated[PrincipalT], Depends(authenticate)],
    ) -> Authenticated[PrincipalT]:
        admission(authenticated.principal)
        return authenticated

    async def current_principal(
        authenticated: Annotated[Authenticated[PrincipalT], Depends(authenticate)],
    ) -> PrincipalT:
        """The default auth dependency: authenticated AND admitted."""
        admission(authenticated.principal)
        return authenticated.principal

    async def authenticated_principal(
        authenticated: Annotated[Authenticated[PrincipalT], Depends(authenticate)],
    ) -> PrincipalT:
        """Authentication without the admission gate.

        Meant for GET /me alone: a blocked or unverified account must still read its
        own state. Any other use needs a justification comment at the call site.
        """
        return authenticated.principal

    async def logout_identity(
        redis_client: Annotated[Redis, Depends(get_redis_client)],
        token: Annotated[str | None, Security(logout_header)] = None,
    ) -> SessionIdentity | None:
        """None instead of an error: `decode_logout_identity` says why."""
        return await decode_logout_identity(token, redis_client, realm)

    async def access_by_refresh(
        request: Request,
        credentials: Annotated[RefreshCredentials, Depends(refresh_credentials)],
        _csrf: Annotated[None, Depends(verify_csrf)],
        session: Annotated[AsyncSession, Depends(get_session)],
        redis_client: Annotated[Redis, Depends(get_redis_client)],
    ) -> tuple[PrincipalT, JWTPayload]:
        payload = await verify_token(request, credentials.token, redis_client)
        try:
            subject_id = payload["sub"]
            mode = payload["mode"]
        except KeyError:
            raise UnauthorizedException(credentials_error) from None
        if mode != "refresh_token":
            raise UnauthorizedException(credentials_error)

        principal = await load_principal(session, repository_factory(), subject_id)
        if not principal:
            raise UnauthorizedException(credentials_error)

        return principal, payload

    async def session_id_from_refresh_token(request: Request) -> str:
        """Session id of the refresh token, for the rate limiter key.

        The session, not the subject: devices of one account must not spend one
        another's refreshes. Only routes the refresh cookie is scoped to can use it.
        """
        credentials = read_refresh_credentials(request, realm)
        if credentials is None:
            raise UnauthorizedException("Authentication token not found")

        redis_client = await get_redis_client(request)
        payload = await verify_token(request, credentials.token, redis_client)
        if payload.get("mode") != "refresh_token":
            raise UnauthorizedException(credentials_error)
        return payload["session_id"]

    async def principal_id_from_access_token(request: Request) -> str:
        """Subject id of the access token, for the rate limiter key.

        It loads no principal: a limiter that queried the database would hand an
        unauthenticated caller a way to make it work. Only a reused refresh token
        presented here may reach the database, once per live session.
        """
        token = request.headers.get("Authorization")
        if not token:
            raise UnauthorizedException("Authentication token not found")

        redis_client = await get_redis_client(request)
        payload = await verify_token(request, token, redis_client)
        if payload.get("mode") != "access_token":
            raise UnauthorizedException(credentials_error)
        try:
            return payload["sub"]
        except KeyError:
            raise UnauthorizedException("Invalid or expired token") from None

    return RealmAuth(
        realm=realm,
        cookie_responder=cookie_responder,
        refresh_credentials=refresh_credentials,
        refresh_transport=refresh_transport,
        verify_csrf=verify_csrf,
        authenticate=authenticate,
        current_principal=current_principal,
        current_principal_with_session=current_principal_with_session,
        authenticated_principal=authenticated_principal,
        logout_identity=logout_identity,
        access_by_refresh=access_by_refresh,
        session_id_from_refresh_token=session_id_from_refresh_token,
        principal_id_from_access_token=principal_id_from_access_token,
    )
