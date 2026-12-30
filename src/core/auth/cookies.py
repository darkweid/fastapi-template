from typing import Final

from fastapi import Response

from loggers import get_logger
from src.core.auth.csrf import build_csrf_token, verify_csrf_token
from src.core.auth.errors import CsrfFailedError
from src.core.auth.realm import AuthRealm
from src.core.auth.token_transport import TokenTransport
from src.core.errors.exceptions import InfrastructureException
from src.core.schemas import TokenModel
from src.main.config import CookieConfig

logger = get_logger(__name__)

CSRF_HEADER_NAME: Final[str] = "X-CSRF-Token"
# Site-wide: an SPA served at "/" cannot read a cookie scoped to the refresh
# route. The value is worthless without the httponly refresh cookie.
CSRF_COOKIE_PATH: Final[str] = "/"

CSRF_FAILURE_MESSAGE: Final[str] = "CSRF validation failed"


class TokenCookieResponder:
    """The auth cookie policy of one realm and the CSRF check bound to it."""

    def __init__(
        self,
        realm: AuthRealm,
        cookie_config: CookieConfig,
    ) -> None:
        self._realm = realm
        self._config = cookie_config
        self._max_age = realm.refresh_ttl_minutes() * 60

    def apply(
        self,
        tokens: TokenModel,
        response: Response,
        transport: TokenTransport,
    ) -> TokenModel:
        """Shape the token response for the requested transport.

        COOKIE moves the refresh token from the body to an httponly cookie and adds
        the CSRF token to the body, because a cross-origin SPA cannot read an
        API-origin cookie. BODY sets no cookie and needs no CSRF token.
        """
        if transport is TokenTransport.BODY:
            return tokens

        refresh_token = tokens.refresh_token
        if refresh_token is None:
            raise InfrastructureException(
                "Cannot apply cookie transport without a refresh token"
            )

        csrf_token = build_csrf_token(refresh_token, self._config.CSRF_SECRET_KEY)
        self._set_cookie(
            response,
            self._realm.refresh_cookie,
            refresh_token,
            path=self._realm.refresh_cookie_path,
            httponly=True,
        )
        self._set_cookie(
            response,
            self._realm.csrf_cookie,
            csrf_token,
            path=CSRF_COOKIE_PATH,
            httponly=False,
        )
        # bandit reads a literal next to a "refresh_token" key as a credential;
        # here the field is cleared.
        return tokens.model_copy(
            update={"refresh_token": None, "csrf_token": csrf_token}  # nosec B105
        )

    def clear(self, response: Response, transport: TokenTransport) -> None:
        """Expire both auth cookies; a no-op for BODY."""
        if transport is TokenTransport.BODY:
            return

        self._set_cookie(
            response,
            self._realm.refresh_cookie,
            "",
            path=self._realm.refresh_cookie_path,
            httponly=True,
            max_age=0,
        )
        self._set_cookie(
            response,
            self._realm.csrf_cookie,
            "",
            path=CSRF_COOKIE_PATH,
            httponly=False,
            max_age=0,
        )

    def verify_csrf(self, refresh_token: str, provided: str | None) -> None:
        """Both failures return one message, so an attacker does not learn which half
        was wrong."""
        if verify_csrf_token(refresh_token, provided, self._config.CSRF_SECRET_KEY):
            return

        if provided is None:
            logger.debug("[CSRF] Refresh request from cookie carried no CSRF header.")
        else:
            logger.warning("[CSRF] Refresh request carried a mismatched CSRF token.")

        raise CsrfFailedError(CSRF_FAILURE_MESSAGE)

    def _set_cookie(
        self,
        response: Response,
        key: str,
        value: str,
        *,
        path: str,
        httponly: bool,
        max_age: int | None = None,
    ) -> None:
        response.set_cookie(
            key=key,
            value=value,
            max_age=self._max_age if max_age is None else max_age,
            path=path,
            domain=self._config.COOKIE_DOMAIN,
            secure=self._config.COOKIE_SECURE,
            httponly=httponly,
            samesite=self._config.COOKIE_SAMESITE,
        )
