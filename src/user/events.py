from src.event_log.enums import ObjectType
from src.event_log.events import DomainEvent
from src.user.enums import UserRole


class UserRegistered(DomainEvent):
    code = "user.registered"
    object_type = ObjectType.USER


class UnverifiedUserDeleted(DomainEvent):
    code = "user.unverified_deleted"
    object_type = ObjectType.USER


class UserEmailVerified(DomainEvent):
    code = "user.email_verified"
    object_type = ObjectType.USER


class UserSignedIn(DomainEvent):
    code = "user.signed_in"
    object_type = ObjectType.USER


class UserSignInFailed(DomainEvent):
    """No `object_type`: a failed sign-in may name no existing account. The address is
    stored unmasked, readable only with `Permission.VIEW_LOGS`: a masked one could
    not be matched against the account it targeted."""

    code = "user.sign_in_failed"

    email: str
    reason: str


class UserSignedOut(DomainEvent):
    code = "user.signed_out"
    object_type = ObjectType.USER

    all_sessions: bool


class UserRefreshReuseDetected(DomainEvent):
    """A rotated-out refresh token came back, so the owner or a thief holds a copy the
    other already used. Its session ended."""

    code = "user.refresh_reuse_detected"
    object_type = ObjectType.USER

    session_id: str


class UserPasswordChanged(DomainEvent):
    code = "user.password_changed"
    object_type = ObjectType.USER


class UserPasswordResetRequested(DomainEvent):
    """By an actor that has proved nothing yet: this row and `user.password_reset`
    together tell a takeover attempt from a forgotten password."""

    code = "user.password_reset_requested"
    object_type = ObjectType.USER


class UserPasswordReset(DomainEvent):
    code = "user.password_reset"
    object_type = ObjectType.USER


class UserRoleGranted(DomainEvent):
    code = "user.role_granted"
    object_type = ObjectType.USER

    role: UserRole


class UserProfileUpdated(DomainEvent):
    code = "user.profile_updated"
    object_type = ObjectType.USER

    fields: list[str]
