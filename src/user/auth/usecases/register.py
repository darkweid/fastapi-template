from typing import Annotated

from fastapi import Depends
from redis.exceptions import RedisError

from loggers import get_logger
from src.core.auth.send_throttle import ThrottleSlot
from src.core.database.session import get_unit_of_work
from src.core.database.uow import ApplicationUnitOfWork
from src.core.errors.exceptions import InstanceProcessingException
from src.core.utils.security import hash_password
from src.event_log.actor import Actor
from src.user.auth.realm import USER_AUTH_REALM, VERIFICATION_PURPOSE
from src.user.auth.schemas import CreateUserModel
from src.user.auth.services.email_notifier import (
    EmailNotifier,
    get_verification_notifier,
)
from src.user.events import UserRegistered
from src.user.models import User
from src.user.schemas import UserProfileViewModel

logger = get_logger(__name__)


class RegisterUseCase:
    """Register a user and queue the verification email in the same transaction.

    The email claims the window a resend claims: while that is taken no email is
    queued, and the registration still succeeds. With Redis unreachable it is queued
    unthrottled, or an outage would stop registration. The user row is flushed
    before the claim, so a duplicate claims nothing.

    A duplicate email or username is answered 409 by the database error middleware.
    """

    def __init__(
        self,
        uow: ApplicationUnitOfWork,
        notifier: EmailNotifier,
    ) -> None:
        self.uow = uow
        self.notifier = notifier

    async def execute(
        self, data: CreateUserModel, ip: str | None = None
    ) -> UserProfileViewModel:
        user_data = data.model_dump()
        raw_password = user_data.pop("password")
        user_data["password_hash"] = await hash_password(raw_password)
        async with self.uow as uow:
            user = await uow.users.create(
                session=uow.session,
                data=user_data,
            )
            await uow.flush()
            slot = await self._queue_verification(uow, user)
            try:
                # Nothing has proved yet that the caller owns the address.
                await uow.publish(
                    Actor.anonymous(ip=ip), UserRegistered(object_id=user.id)
                )
                await uow.commit()
            except BaseException:
                if slot:
                    await self.notifier.release_throttle(slot)
                raise

        logger.info("[Register User] User %s registered successfully.", user.id)
        return UserProfileViewModel.model_validate(user)

    async def _queue_verification(
        self, uow: ApplicationUnitOfWork, user: User
    ) -> ThrottleSlot | None:
        throttle_key = USER_AUTH_REALM.keys.link_sends(VERIFICATION_PURPOSE, user.email)
        try:
            return await self.notifier.send(
                uow=uow, user=user, throttle_key=throttle_key
            )
        except InstanceProcessingException:
            logger.info("[Register User] Verification email skipped by the throttle.")
        except RedisError:
            logger.warning("[Register User] Throttle unavailable, email unthrottled.")
            return await self.notifier.send(uow=uow, user=user)
        return None


def get_register_use_case(
    uow: Annotated[ApplicationUnitOfWork, Depends(get_unit_of_work)],
    notifier: Annotated[EmailNotifier, Depends(get_verification_notifier)],
) -> RegisterUseCase:
    return RegisterUseCase(uow=uow, notifier=notifier)
