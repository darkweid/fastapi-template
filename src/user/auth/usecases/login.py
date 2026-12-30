from contextlib import suppress
from typing import Annotated, NoReturn

from fastapi import Depends
from redis.asyncio import Redis
from redis.exceptions import RedisError

from loggers import get_logger
from src.core.auth.errors import InvalidCredentialsError
from src.core.auth.session_issuance import LoginThrottle, issue_session_pair
from src.core.database.detached import detached_read
from src.core.database.session import get_unit_of_work
from src.core.database.uow import ApplicationUnitOfWork
from src.core.redis.dependencies import get_redis_client
from src.core.schemas import TokenModel
from src.core.utils.security import (
    DUMMY_PASSWORD_HASH,
    hash_password,
    mask_email,
    needs_password_rehash,
    password_still_matches,
    verify_password,
)
from src.event_log.actor import Actor
from src.user.auth.realm import USER_AUTH_REALM
from src.user.auth.schemas import LoginUserModel
from src.user.events import UserSignedIn, UserSignInFailed
from src.user.models import User
from src.user.policies import (
    INVALID_CREDENTIALS_MESSAGE,
    account_access_violation,
    ensure_can_authenticate,
)

logger = get_logger(__name__)

# Per email, for credential stuffing spread over many addresses; far above any
# honest retry. Anyone who knows the email can fill the window and block login
# for its remainder: a password reset clears it.
LOGIN_FAILURES_LIMIT = 25
LOGIN_FAILURES_WINDOW_SECONDS = 15 * 60


class LoginUserUseCase:
    """Log in a user and issue an access and refresh token pair.

    The attempt takes a slot of the per-email window before any database or hash
    work. A refused password keeps it, a sign-in clears the window, and any other
    failure gives it back, except a cancelled attempt, whose hash may still be
    running, and one that lost the Redis reply.

    Wrong credentials, an unverified and a blocked account all answer
    InvalidCredentialsError, and an unknown email is verified against a dummy hash,
    so neither the answer nor its timing tells them apart.
    """

    def __init__(
        self,
        uow: ApplicationUnitOfWork,
        redis_client: Redis,
    ) -> None:
        self.uow = uow
        self.redis_client = redis_client
        self.throttle = LoginThrottle(
            USER_AUTH_REALM, LOGIN_FAILURES_LIMIT, LOGIN_FAILURES_WINDOW_SECONDS
        )
        self._password_refused = False

    async def execute(
        self,
        data: LoginUserModel,
        ip: str | None = None,
    ) -> TokenModel:
        await self.throttle.take(data.email, self.redis_client)
        try:
            return await self._sign_in(data, ip)
        except Exception:
            if not self._password_refused:
                # The attempt's own error is the one to answer; the slot expires
                # with the window.
                with suppress(RedisError):
                    await self.throttle.give_back(data.email, self.redis_client)
            raise

    async def _sign_in(self, data: LoginUserModel, ip: str | None) -> TokenModel:
        # Outside any transaction: Argon2 waits for a bounded executor, and a
        # pooled connection held through that wait starves the API.
        async with detached_read(self.uow.session) as read:
            candidate = await self.uow.users.get_single(
                self.uow.session, email=data.email
            )
            read.detach(candidate)

        verified_hash = candidate.password_hash if candidate else DUMMY_PASSWORD_HASH
        password_matches = await verify_password(data.password, verified_hash)
        if candidate is None or not password_matches:
            async with self.uow as uow:
                await self._reject_credentials(
                    uow,
                    data.email,
                    ip,
                    reason="unknown_email" if candidate is None else "wrong_password",
                )

        new_hash = await self._rehash_if_needed(candidate, data.password)

        async with self.uow as uow:
            # Held until the session is in Redis and the commit is done: a
            # password change takes the same lock before it wipes sessions, so
            # it either sees this session or has already replaced the hash.
            user = await uow.users.get_single(
                uow.session,
                for_update=True,
                id=candidate.id,
            )
            if user is None or not await password_still_matches(
                data.password, verified_hash, user.password_hash
            ):
                await self._reject_credentials(
                    uow, data.email, ip, reason="wrong_password"
                )

            violation = account_access_violation(user)
            if violation is not None:
                logger.debug(
                    "[LoginUser] Account of '%s' fails admission (%s).",
                    mask_email(data.email),
                    violation,
                )
                # The password matched, so the attempt is the account owner's.
                await uow.publish(
                    Actor.user(user.id, ip=ip),
                    UserSignInFailed(email=data.email, reason=violation),
                )
                await uow.commit()
                # After the commit, which completed the UoW: nothing may touch
                # it again.
                ensure_can_authenticate(user)

            # A row rehashed or changed meanwhile keeps its own newer hash.
            if new_hash is not None and user.password_hash == verified_hash:
                await uow.users.update(
                    uow.session, {"password_hash": new_hash}, id=user.id
                )
            # The session before the row that records it, the commit last: a
            # Redis failure must leave no `user.signed_in`. A failed commit
            # strands a session nobody holds tokens for, and it expires.
            tokens = await issue_session_pair(
                realm=USER_AUTH_REALM,
                subject_id=str(user.id),
                redis_client=self.redis_client,
            )
            await self.throttle.clear(data.email, self.redis_client)
            await uow.publish(
                Actor.user(user.id, ip=ip),
                UserSignedIn(object_id=user.id),
            )
            await uow.commit()
            return tokens

    async def _reject_credentials(
        self,
        uow: ApplicationUnitOfWork,
        email: str,
        ip: str | None,
        *,
        reason: str,
    ) -> NoReturn:
        logger.debug(
            "[LoginUser] Credentials for '%s' rejected (%s).",
            mask_email(email),
            reason,
        )
        # Before the write below: its failure must not return the slot.
        self._password_refused = True
        # Anonymous even for an existing account: nothing proves who made the
        # attempt.
        await uow.publish(
            Actor.anonymous(ip=ip), UserSignInFailed(email=email, reason=reason)
        )
        await uow.commit()
        raise InvalidCredentialsError(INVALID_CREDENTIALS_MESSAGE)

    async def _rehash_if_needed(self, user: User, raw_password: str) -> str | None:
        # An account that fails admission is not rehashed: the extra Argon2 call
        # would tell a correct password from a wrong one by timing.
        if account_access_violation(user) is not None:
            return None
        if not needs_password_rehash(user.password_hash):
            return None
        return await hash_password(raw_password)


def get_login_user_use_case(
    uow: Annotated[ApplicationUnitOfWork, Depends(get_unit_of_work)],
    redis_client: Annotated[Redis, Depends(get_redis_client)],
) -> LoginUserUseCase:
    return LoginUserUseCase(
        uow=uow,
        redis_client=redis_client,
    )
