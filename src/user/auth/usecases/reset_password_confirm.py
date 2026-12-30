from functools import partial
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
from src.user.cache_keys import user_cache_keys
from src.user.events import UserEmailVerified, UserPasswordReset
from src.user.policies import account_blocked, verification_pending

logger = get_logger(__name__)


class ResetPasswordConfirmUseCase:
    """
    Confirm a password reset with a single-use token and store the new password.

    An invalid, expired or superseded token answers success=False instead of
    raising, so a wrong token cannot be told apart from a wrong email. A blocked
    account is refused the same way, sessions and login-failure counter left
    alone; that is decided on the locked row and after hashing, so neither the
    answer nor its timing tells it apart.

    An unverified account is verified by the reset: the link reached the same
    mailbox a verification mail would, and without it the new password could not
    sign in.

    The link is spent under the row lock, after the cache invalidation, so a
    refused invalidation leaves it usable. Of two concurrent submissions one sets
    its password and the other finds the link spent; a link retired since it was
    read changes nothing either. A blocked or missing account spends its link
    too. Whatever fails after that, the commit included, costs the link and the
    user asks for another; the count of reset mails to the address is cleared
    with it, so that request is mailed.

    Side effects:
    - Appends `user.password_reset` to the event log, in this transaction, and
      `user.email_verified` when the reset verified the account.
    - Deletes every session key of the user before the commit rather than
      after: with Redis unavailable the change then fails as a whole, instead
      of leaving a new password alongside sessions that still hold the old one.
    - Clears the per-email login-failure counter. The reset proves mailbox
      ownership, so a throttled address must not stay locked out of login.
    - Bumps the user:{id} cache namespace version twice, before the link is
      spent and after the commit.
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
            # The locked read waits for a sign-in holding the row, and the wipe
            # comes after it: that sign-in has its session in the index by
            # then, and a later one finds the new hash.
            locked_user = await uow.users.get_single(
                uow.session,
                for_update=True,
                populate_existing=True,
                email=normalized_email,
            )
            if not locked_user or account_blocked(locked_user):
                # Left live, the link would buy an Argon2 hash with every repeat.
                await self._spend_link(normalized_email, jti)
                logger.info(
                    "[ResetPasswordConfirm] User with email %s not found or blocked.",
                    mask_email(normalized_email),
                )
                return SuccessResponse(success=False)

            # Before the first change in Redis: a refused invalidation then changes
            # nothing there. The second one retires what a reader stored until the
            # commit.
            await self.cache.invalidate(user_cache_keys.namespace(locked_user.id))
            uow.add_after_commit_hook(
                partial(
                    self.cache.invalidate, user_cache_keys.namespace(locked_user.id)
                )
            )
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
            # A successful reset proves mailbox ownership: clear the
            # login-failure throttle so an attacker who filled the window
            # with wrong passwords cannot keep the real owner locked out.
            await self.redis_client.delete(
                USER_AUTH_REALM.keys.login_failures(normalized_email)
            )
            # Attributed to the account: the spent token proved the caller
            # reads its mailbox. Whether that caller is the owner is what
            # the preceding `user.password_reset_requested` row helps answer.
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
