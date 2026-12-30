from enum import StrEnum
from typing import Protocol

from src.core.auth.errors import InvalidCredentialsError
from src.user.auth.errors import UserBlockedError, UserNotVerifiedError

INVALID_CREDENTIALS_MESSAGE = "Incorrect email or password."


class AccountLike(Protocol):
    """A Protocol, so the rule needs no sqlalchemy and is tested with a plain object."""

    is_active: bool
    is_verified: bool


class AccountAccessViolation(StrEnum):
    BLOCKED = "blocked"
    NOT_VERIFIED = "not_verified"


def account_access_violation(user: AccountLike) -> AccountAccessViolation | None:
    """Blocked wins over unverified: verifying an email must not lift a block."""
    if not user.is_active:
        return AccountAccessViolation.BLOCKED
    if not user.is_verified:
        return AccountAccessViolation.NOT_VERIFIED
    return None


def account_blocked(user: AccountLike) -> bool:
    """A blocked account gets no mailed link, and one it already holds is refused like
    an invalid token: neither may confirm that the account exists."""
    return account_access_violation(user) is AccountAccessViolation.BLOCKED


def ensure_can_authenticate(user: AccountLike) -> None:
    """Login gate: every violation is an InvalidCredentialsError, since a login answer
    must not reveal that an account exists or its state."""
    if account_access_violation(user) is not None:
        raise InvalidCredentialsError(INVALID_CREDENTIALS_MESSAGE)


def ensure_can_use_session(user: AccountLike) -> None:
    """Gate for a caller whose valid token already proved that the account exists, so
    the reason is reported."""
    violation = account_access_violation(user)
    if violation is AccountAccessViolation.BLOCKED:
        raise UserBlockedError("User is blocked")
    if violation is AccountAccessViolation.NOT_VERIFIED:
        raise UserNotVerifiedError("User is not verified")


def verification_pending(user: AccountLike) -> bool:
    return not user.is_verified
