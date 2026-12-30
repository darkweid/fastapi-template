from functools import partial
from typing import Annotated, NoReturn

from fastapi import Depends
import jwt
from redis.asyncio import Redis

from loggers import get_logger
from src.core.auth.challenges import ActiveChallengeRegistry
from src.core.auth.errors import InvalidCredentialsError
from src.core.auth.one_time_tokens import read_one_time_token
from src.core.cache.interface import Cache
from src.core.cache.runtime import get_cache
from src.core.database.detached import detached_read
from src.core.database.session import get_unit_of_work
from src.core.database.uow import ApplicationUnitOfWork
from src.core.errors.exceptions import UnauthorizedException
from src.core.redis.dependencies import get_redis_client
from src.core.schemas import SuccessResponse
from src.core.utils.security import (
    mask_email,
    password_still_matches,
    verify_password,
)
from src.event_log.actor import Actor
from src.user.auth.realm import USER_AUTH_REALM, VERIFICATION_PURPOSE
from src.user.auth.schemas import VerifyEmailRequestModel
from src.user.cache_keys import user_cache_keys
from src.user.events import UserEmailVerified
from src.user.models import User
from src.user.policies import (
    INVALID_CREDENTIALS_MESSAGE,
    account_blocked,
    verification_pending,
)

logger = get_logger(__name__)


class VerifyEmailUseCase:
    """
    Verify an email address with a mailed link and the account's password.

    The link proves the mailbox and the password proves who registered: without
    it, the owner of an address a stranger signed up with would activate an
    account whose password the stranger knows. That owner resets the password
    instead, which verifies the account too.

    An invalid, expired, spent or superseded token, an email naming no user and a
    blocked account answer success=False instead of raising - the endpoint must
    not confirm who has an account. An account verified some other way answers
    success. All of these are decided before Argon2 runs, and none spends the
    link.

    The link is spent under the row lock, once the password has matched the hash
    the row holds then. Of two concurrent requests one verifies and the other
    finds the account verified or the link spent. A failed commit burns the link
    and the user asks for a new one; the count of verification mails to the
    address is cleared with it, so that request is mailed.

    Side effects:
    - Appends `user.email_verified` to the event log when the flag is set.

    Errors:
    - InvalidCredentialsError: wrong password; the link stays usable.
    """

    def __init__(
        self,
        uow: ApplicationUnitOfWork,
        redis_client: Redis,
        cache: Cache,
    ) -> None:
        self.uow = uow
        self.redis_client = redis_client
        self.cache = cache

    async def execute(
        self, data: VerifyEmailRequestModel, ip: str | None = None
    ) -> SuccessResponse:
        try:
            email, jti = await read_one_time_token(
                data.token,
                realm=USER_AUTH_REALM,
                purpose=VERIFICATION_PURPOSE,
                redis_client=self.redis_client,
                expected_mode="verification_token",
            )
        except UnauthorizedException:
            logger.info("[VerifyEmail] Token JTI is inactive or invalid.")
            return SuccessResponse(success=False)

        except jwt.ExpiredSignatureError:
            logger.info("[VerifyEmail] Token has expired.")
            return SuccessResponse(success=False)

        except jwt.InvalidTokenError:
            logger.info("[VerifyEmail] Token is invalid.")
            return SuccessResponse(success=False)

        async with detached_read(self.uow.session) as read:
            row = await self.uow.users.get_single(self.uow.session, email=email)
            read.detach(row)
        candidate = self._pending_account(row, email)
        if isinstance(candidate, SuccessResponse):
            return candidate

        verified_hash = candidate.password_hash
        if not await verify_password(data.password, verified_hash):
            self._reject_password(email)

        async with self.uow as uow:
            row = await uow.users.get_single(
                uow.session,
                for_update=True,
                populate_existing=True,
                email=email,
            )
            user = self._pending_account(row, email)
            if isinstance(user, SuccessResponse):
                return user
            if not await password_still_matches(
                data.password, verified_hash, user.password_hash
            ):
                self._reject_password(email)

            # Before the first change in Redis: a refused invalidation then changes
            # nothing there. The second one retires what a reader stored until the
            # commit.
            await self.cache.invalidate(user_cache_keys.namespace(user.id))
            uow.add_after_commit_hook(
                partial(self.cache.invalidate, user_cache_keys.namespace(user.id))
            )
            try:
                await ActiveChallengeRegistry(USER_AUTH_REALM).consume(
                    VERIFICATION_PURPOSE,
                    email,
                    jti,
                    self.redis_client,
                    also_delete=USER_AUTH_REALM.keys.link_sends(
                        VERIFICATION_PURPOSE, email
                    ),
                )
            except UnauthorizedException:
                logger.info("[VerifyEmail] Token was spent or superseded meanwhile.")
                return SuccessResponse(success=False)

            verified_user = await uow.users.update(
                uow.session, {"is_verified": True}, id=user.id
            )
            if not verified_user:
                return SuccessResponse(success=False)
            # Attributed to the account: the caller reads its mailbox and knows
            # its password.
            await uow.publish(
                Actor.user(user.id, ip=ip),
                UserEmailVerified(object_id=user.id),
            )
            await uow.commit()

            logger.info(
                "[VerifyEmail] User with email '%s' verified successfully.",
                mask_email(email),
            )
            return SuccessResponse(success=True)

    @staticmethod
    def _pending_account(user: User | None, email: str) -> User | SuccessResponse:
        """The account when it waits for verification, otherwise the answer."""
        if user is None or account_blocked(user):
            logger.debug(
                "[VerifyEmail] User with email '%s' not found or blocked.",
                mask_email(email),
            )
            return SuccessResponse(success=False)
        if not verification_pending(user):
            logger.debug(
                "[VerifyEmail] User with email '%s' already verified.",
                mask_email(email),
            )
            return SuccessResponse(success=True)
        return user

    @staticmethod
    def _reject_password(email: str) -> NoReturn:
        logger.debug("[VerifyEmail] Wrong password for '%s'.", mask_email(email))
        raise InvalidCredentialsError(INVALID_CREDENTIALS_MESSAGE)


def get_verify_email_use_case(
    uow: Annotated[ApplicationUnitOfWork, Depends(get_unit_of_work)],
    redis_client: Annotated[Redis, Depends(get_redis_client)],
    cache: Annotated[Cache, Depends(get_cache)],
) -> VerifyEmailUseCase:
    return VerifyEmailUseCase(
        uow=uow,
        redis_client=redis_client,
        cache=cache,
    )
