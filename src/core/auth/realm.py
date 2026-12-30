from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cached_property

from src.core.auth.redis_keys import AuthRedisKeyBuilder
from src.core.errors.exceptions import InfrastructureException


# eq=False keeps the dataclass hashable by identity: the generated __eq__ would
# force a __hash__ over the fields, and one of them is a mapping.
@dataclass(frozen=True, eq=False)
class AuthRealm:
    """Everything that distinguishes one authentication contour from another.

    A realm binds the signing secrets, the token lifetimes, the Redis key
    namespace and the cookie contract of one class of principals. Core auth code
    never names a concrete realm - it receives one.
    """

    name: str
    session_secret: Callable[[], str]
    access_ttl_minutes: Callable[[], int]
    refresh_ttl_minutes: Callable[[], int]
    # How long after a rotation the rotated-out refresh token still gets the pair
    # it was exchanged for; 0 turns every replay into a reuse.
    reuse_grace_seconds: Callable[[], int]
    refresh_cookie_path: str
    one_time_secrets: Mapping[str, Callable[[], str]] = field(default_factory=dict)
    refresh_cookie_name: str | None = None
    csrf_cookie_name: str | None = None

    def __post_init__(self) -> None:
        """The session index expires with the refresh lifetime, so an access key
        living longer would outlast the index every session wipe walks. Redis
        refuses an expiry of 0 or less."""
        access, refresh = self.access_ttl_minutes(), self.refresh_ttl_minutes()
        if not 0 < access <= refresh:
            raise ValueError(
                f"Realm '{self.name}': the access token lifetime ({access} min) "
                "must be positive and not exceed the refresh token lifetime "
                f"({refresh} min)"
            )

    @cached_property
    def keys(self) -> AuthRedisKeyBuilder:
        return AuthRedisKeyBuilder(self.name)

    @property
    def refresh_cookie(self) -> str:
        return self.refresh_cookie_name or f"{self.name}_refresh_token"

    @property
    def csrf_cookie(self) -> str:
        return self.csrf_cookie_name or f"{self.name}_csrf_token"

    @property
    def secret(self) -> str:
        # Read at call time, not at construction: tests monkeypatch config.jwt,
        # and an import-time capture would freeze the placeholder value.
        return self.session_secret()

    def one_time_secret(self, purpose: str) -> str:
        """The signing secret for one class of single-use token.

        An unregistered purpose is a realm misconfiguration, not user input:
        the caller asked for a channel this contour never declared.
        """
        getter = self.one_time_secrets.get(purpose)
        if getter is None:
            raise InfrastructureException(
                f"Realm '{self.name}' declares no secret for purpose '{purpose}'"
            )
        return getter()
