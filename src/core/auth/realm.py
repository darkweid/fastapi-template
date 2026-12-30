from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cached_property

from src.core.auth.redis_keys import AuthRedisKeyBuilder
from src.core.errors.exceptions import InfrastructureException


# eq=False keeps the dataclass hashable: a generated __eq__ would need a
# __hash__ over the fields, and one of them is a mapping.
@dataclass(frozen=True, eq=False)
class AuthRealm:
    """Signing secrets, token lifetimes, Redis namespace and cookies of one class of
    principals. Core auth code receives a realm and never names one."""

    name: str
    session_secret: Callable[[], str]
    access_ttl_minutes: Callable[[], int]
    refresh_ttl_minutes: Callable[[], int]
    # How long after a rotation the old refresh token still gets the pair it was
    # exchanged for; 0 turns every replay into a reuse.
    reuse_grace_seconds: Callable[[], int]
    refresh_cookie_path: str
    one_time_secrets: Mapping[str, Callable[[], str]] = field(default_factory=dict)
    refresh_cookie_name: str | None = None
    csrf_cookie_name: str | None = None

    def __post_init__(self) -> None:
        """The session index expires with the refresh lifetime, so a longer-lived access
        key would outlast the index every session wipe walks."""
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
        # Read at call time: tests monkeypatch config.jwt.
        return self.session_secret()

    def one_time_secret(self, purpose: str) -> str:
        """An unregistered purpose is a realm misconfiguration, not user input."""
        getter = self.one_time_secrets.get(purpose)
        if getter is None:
            raise InfrastructureException(
                f"Realm '{self.name}' declares no secret for purpose '{purpose}'"
            )
        return getter()
