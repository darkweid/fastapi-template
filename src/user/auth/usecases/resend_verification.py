from typing import Annotated

from fastapi import Depends

from loggers import get_logger
from src.core.database.session import get_unit_of_work
from src.core.database.uow import ApplicationUnitOfWork
from src.core.errors.exceptions import InstanceProcessingException
from src.core.schemas import SuccessResponse
from src.core.utils.security import mask_email
from src.user.auth.realm import USER_AUTH_REALM, VERIFICATION_PURPOSE
from src.user.auth.schemas import ResendVerificationModel
from src.user.auth.services.email_notifier import (
    EmailNotifier,
    get_verification_notifier,
)
from src.user.policies import account_blocked, verification_pending

logger = get_logger(__name__)


class SendVerificationUseCase:
    """
    Resend the verification email.

    Answers success whether or not anything was sent: an unknown address, an
    already verified one and a blocked account must look identical from outside,
    or the endpoint confirms who has an account. The notifier's throttle slot is
    released when the transaction fails to commit, so a failed attempt does not
    lock the address out of a retry.
    """

    def __init__(
        self,
        uow: ApplicationUnitOfWork,
        notifier: EmailNotifier,
    ) -> None:
        self.uow = uow
        self.notifier = notifier

    async def execute(self, data: ResendVerificationModel) -> SuccessResponse:
        async with self.uow as uow:
            user = await uow.users.get_single(session=uow.session, email=data.email)
            if not user:
                logger.debug(
                    "[ResendVerification] User with email '%s' not found.",
                    mask_email(data.email),
                )
                return SuccessResponse(success=True)
            if account_blocked(user):
                logger.debug(
                    "[ResendVerification] User with email '%s' is blocked.",
                    mask_email(data.email),
                )
                return SuccessResponse(success=True)
            if not verification_pending(user):
                logger.debug(
                    "[ResendVerification] User with email '%s' already verified.",
                    mask_email(data.email),
                )
                return SuccessResponse(success=True)

            throttle_key = USER_AUTH_REALM.keys.link_sends(
                VERIFICATION_PURPOSE, user.email
            )
            try:
                slot = await self.notifier.send(
                    uow=uow,
                    user=user,
                    throttle_key=throttle_key,
                )
            except InstanceProcessingException:
                logger.debug(
                    "[ResendVerification] Skip sending to email '%s' due to throttle",
                    mask_email(data.email),
                )
                return SuccessResponse(success=True)

            try:
                await uow.commit()
            except BaseException:
                # The rollback discards the outbox row, but the throttle slot in
                # Redis survives it: release it so a retry does not wait out the
                # interval with no email queued.
                if slot:
                    await self.notifier.release_throttle(slot)
                raise
            return SuccessResponse(success=True)


def get_send_verification_use_case(
    uow: Annotated[ApplicationUnitOfWork, Depends(get_unit_of_work)],
    notifier: Annotated[EmailNotifier, Depends(get_verification_notifier)],
) -> SendVerificationUseCase:
    return SendVerificationUseCase(uow=uow, notifier=notifier)
