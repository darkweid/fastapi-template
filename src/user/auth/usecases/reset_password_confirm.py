from typing import Annotated

from fastapi import Depends
import jwt
from redis.asyncio import Redis

from loggers import get_logger
from src.core.auth.challenges import ActiveChallengeRegistry
from src.core.auth.one_time_tokens import read_one_time_token
from src.core.auth.token_helpers import invalidate_all_sessions
from src.core.cache.interface import Cache
from src.core.cache.runtime import get_cache
from src.core.database.session import get_unit_of_work
from src.core.database.uow import ApplicationUnitOfWork
from src.core.errors.exceptions import UnauthorizedException
from src.core.redis.dependencies import get_redis_client
from src.core.schemas import SuccessResponse
from src.core.utils.security import hash_password, mask_email
from src.event_log.actor import Actor
from src.user.auth.realm import RESET_PASSWORD_PURPOSE, USER_AUTH_REALM
from src.user.auth.schemas import ResetPasswordModel
from src.user.cache_invalidation import invalidate_cached_user
from src.user.events import UserEmailVerified, UserPasswordReset
from src.user.policies import account_blocked, verification_pending

logger = get_logger(__name__)


class ResetPasswordConfirmUseCase:
    """Confirm a password reset with a single-use token and store the new password.

    An invalid, expired or superseded token answers success=False. A blocked account
    is refused the same way, on the locked row and after hashing, so neither the
    answer nor its timing tells it apart. An unverified account is verified by the
    reset: the link reached the same mailbox.

    The link is spent under the row lock, after the cache invalidation, so a refused
    invalidation leaves it usable. A blocked or missing account spends its link too.
    A later failure, the commit included, costs the link; the count of reset mails
    is cleared with it, so the next request is mailed.

    Every session is deleted before the commit: with Redis unavailable the change
    fails as a whole, instead of leaving sessions that outlive the old password.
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
        self,
        data: ResetPasswordModel,
        ip: str | None = None,
    ) -> SuccessResponse:
        try:
            normalized_email, jti = await read_one_time_token(
                data.token,
                realm=USER_AUTH_REALM,
                purpose=RESET_PASSWORD_PURPOSE,
                redis_client=self.redis_client,
                expected_mode="reset_password_token",
            )
        except UnauthorizedException:
            logger.info("[ResetPasswordConfirm] Token JTI is inactive or invalid.")
            return SuccessResponse(success=False)

        except jwt.ExpiredSignatureError:
            logger.info("[ResetPasswordConfirm] Token has expired.")
            return SuccessResponse(success=False)

        except jwt.InvalidTokenError:
            logger.info("[ResetPasswordConfirm] Token is invalid.")
            return SuccessResponse(success=False)

        new_password_hash = await hash_password(data.password)
        async with self.uow as uow:
            # The lock waits for a sign-in holding the row: its session is in
            # the index by the time of the wipe, and a later sign-in finds the
            # new hash.
            locked_user = await uow.users.get_single(
                uow.session,
                for_update=True,
                email=normalized_email,
            )
            if not locked_user or account_blocked(locked_user):
                # Left live, the link would buy an Argon2 hash with every
                # repeat.
                await self._spend_link(normalized_email, jti)
                logger.info(
                    "[ResetPasswordConfirm] User with email %s not found or blocked.",
                    mask_email(normalized_email),
                )
                return SuccessResponse(success=False)

            # Before the first change in Redis, so a refused invalidation
            # changes nothing there.
            await invalidate_cached_user(uow, self.cache, locked_user.id)
            if not await self._spend_link(normalized_email, jti):
                logger.info(
                    "[ResetPasswordConfirm] Token was spent or superseded meanwhile."
                )
                return SuccessResponse(success=False)

            verifies = verification_pending(locked_user)
            user = await uow.users.update(
                uow.session,
                {"password_hash": new_password_hash, "is_verified": True},
                id=locked_user.id,
            )
            if not user:
                return SuccessResponse(success=False)
            await uow.flush()
            await invalidate_all_sessions(
                str(user.id), self.redis_client, keys=USER_AUTH_REALM.keys
            )
            # The reset proves mailbox ownership: an attacker who filled the
            # window with wrong passwords cannot keep the owner locked out.
            await self.redis_client.delete(
                USER_AUTH_REALM.keys.login_failures(normalized_email)
            )
            # The spent token proved that the caller reads the account's
            # mailbox.
            await uow.publish(
                Actor.user(user.id, ip=ip),
                UserPasswordReset(object_id=user.id),
            )
            if verifies:
                await uow.publish(
                    Actor.user(user.id, ip=ip),
                    UserEmailVerified(object_id=user.id),
                )
            await uow.commit()
            logger.debug(
                "[ResetPasswordConfirm] All user %s sessions invalidated.",
                mask_email(normalized_email),
            )
            logger.info(
                "[ResetPasswordConfirm] Successfully changed password for user "
                "with email %s.",
                mask_email(normalized_email),
            )
            return SuccessResponse(success=True)

    async def _spend_link(self, email: str, jti: str) -> bool:
        """False when the link was spent or superseded since it was read."""
        try:
            await ActiveChallengeRegistry(USER_AUTH_REALM).consume(
                RESET_PASSWORD_PURPOSE,
                email,
                jti,
                self.redis_client,
                also_delete=USER_AUTH_REALM.keys.link_sends(
                    RESET_PASSWORD_PURPOSE, email
                ),
            )
        except UnauthorizedException:
            return False
        return True


def get_reset_password_confirm_use_case(
    uow: Annotated[ApplicationUnitOfWork, Depends(get_unit_of_work)],
    redis_client: Annotated[Redis, Depends(get_redis_client)],
    cache: Annotated[Cache, Depends(get_cache)],
) -> ResetPasswordConfirmUseCase:
    return ResetPasswordConfirmUseCase(
        uow=uow,
        redis_client=redis_client,
        cache=cache,
    )
