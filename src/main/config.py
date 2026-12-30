from functools import lru_cache
import json
import os
import re
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlparse, urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from src.core.proxy_headers import (
    MIN_TRUSTED_IPV4_PREFIX,
    MIN_TRUSTED_IPV6_PREFIX,
    too_wide_trusted_networks,
    unmatchable_trusted_hosts,
)

# Shortest secret the app accepts anywhere. Matches the HMAC-SHA256 block size,
# which is the weakest signature the JWT algorithm allowlist permits.
SECRET_MIN_LENGTH = 32

# An Origin header as a browser writes it, the default port left out. Any scheme:
# a mobile shell sends `capacitor://localhost`.
_ORIGIN = re.compile(
    r"(?P<scheme>[a-z][a-z0-9+.-]*)://"
    r"(?:[a-z0-9_.-]+|\[[0-9a-f:.]+\])"
    r"(?::(?P<port>[1-9][0-9]{0,4}))?"
)
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _is_origin(value: str) -> bool:
    match = _ORIGIN.fullmatch(value)
    if match is None:
        return False
    port = int(match["port"] or 0)
    return port <= 65535 and port != _DEFAULT_PORTS.get(match["scheme"], -1)


class Section(BaseSettings):
    """
    Every section extends this one.

    A failed validation is printed with the setting's name and without its value:
    the value is often a password, and the error ends up in the deploy log.
    """

    model_config = SettingsConfigDict(extra="ignore", hide_input_in_errors=True)


class S3Config(Section):
    S3_ENABLED: bool = False
    S3_BUCKET_NAME: str | None = None
    S3_ACCESS_KEY_ID: str | None = None
    S3_SECRET_ACCESS_KEY: str | None = None
    S3_REGION_NAME: str | None = None
    # At most 7 days, the longest lifetime S3 signs.
    S3_PRE_SIGNED_URL_SECONDS: int = Field(300, gt=0, le=604800)
    S3_ENDPOINT_URL: str | None = None
    S3_ADDRESSING_STYLE: str | None = None
    S3_SIGNATURE_VERSION: str = "s3v4"
    S3_VERIFY_SSL: bool = True
    S3_CA_BUNDLE: str | None = None
    S3_TREAT_ACCESS_DENIED_AS_MISSING: bool = False
    S3_CONNECT_TIMEOUT_SECONDS: int = Field(5, gt=0)
    S3_READ_TIMEOUT_SECONDS: int = Field(120, gt=0)
    S3_RETRY_MAX_ATTEMPTS: int = Field(3, gt=0)
    S3_RETRY_MODE: str = "standard"
    S3_MAX_UPLOAD_SIZE_BYTES: int = Field(20 * 1024 * 1024, gt=0)

    @field_validator(
        "S3_ENDPOINT_URL",
        "S3_ADDRESSING_STYLE",
        "S3_CA_BUNDLE",
        mode="before",
    )
    @classmethod
    def normalize_optional_fields(cls, value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, str) and value.strip() == "":
            return None
        return str(value)

    @field_validator("S3_SIGNATURE_VERSION", "S3_RETRY_MODE", mode="before")
    @classmethod
    def normalize_string_fields(cls, value: Any) -> str:
        if value is None:
            return ""
        return str(value).strip()

    @field_validator("S3_SIGNATURE_VERSION")
    @classmethod
    def default_signature_version(cls, value: str) -> str:
        return value or "s3v4"

    @field_validator("S3_RETRY_MODE")
    @classmethod
    def default_retry_mode(cls, value: str) -> str:
        return value or "standard"

    @model_validator(mode="after")
    def require_credentials_when_enabled(self) -> S3Config:
        if not self.S3_ENABLED:
            return self
        missing = [
            name
            for name in (
                "S3_BUCKET_NAME",
                "S3_ACCESS_KEY_ID",
                "S3_SECRET_ACCESS_KEY",
                "S3_REGION_NAME",
            )
            if not getattr(self, name)
        ]
        if missing:
            raise ValueError(f"S3_ENABLED=true requires: {', '.join(missing)}")
        return self


class BroadcastingConfig(Section):
    EMAIL_SERVER: str
    EMAIL_PORT: int
    EMAIL_PASSWORD: str
    EMAIL_USER: str
    EMAIL_FROM_NAME: str
    # Blank means EMAIL_USER.
    EMAIL_FROM_ADDRESS: str = ""
    EMAIL_LOGO_URL: str = ""
    EMAIL_USE_TLS: bool
    EMAIL_STARTTLS: bool
    VALIDATE_CERTS: bool


class RedisConfig(Section):
    REDIS_HOST: str
    REDIS_PORT: int
    REDIS_PASSWORD: str
    REDIS_DATABASE: str
    REDIS_TASKS_DATABASE: str = "1"
    # Per client and process. A command above it waits for a free connection.
    REDIS_MAX_CONNECTIONS: int = Field(50, gt=0)

    @property
    def dsn(self) -> str:
        # quote(safe="") because generated passwords routinely contain @ / % :
        # and every URL parser downstream would silently misread the DSN.
        return (
            f"redis://:"
            f"{quote(self.REDIS_PASSWORD, safe='')}@"
            f"{self.REDIS_HOST}:"
            f"{self.REDIS_PORT}/"
            f"{self.REDIS_DATABASE}"
        )

    @property
    def tasks_dsn(self) -> str:
        return (
            f"redis://:"
            f"{quote(self.REDIS_PASSWORD, safe='')}@"
            f"{self.REDIS_HOST}:"
            f"{self.REDIS_PORT}/"
            f"{self.REDIS_TASKS_DATABASE}"
        )


_INVALID_CACHE_REDIS_URL = (
    "CACHE_REDIS_URL is not a valid redis URL; percent-encode the password"
)


class CacheConfig(Section):
    CACHE_ENABLED: bool = True
    CACHE_DEFAULT_TTL: int = Field(60, gt=0)
    CACHE_KEY_PREFIX: str = "cache"
    # Blank keeps the cache on the application's Redis. A URL moves the cache, in
    # the API and the worker alike, to an instance of its own, which may run an
    # eviction policy. SecretStr because the URL carries that instance's password.
    CACHE_REDIS_URL: SecretStr = SecretStr("")

    @field_validator("CACHE_REDIS_URL")
    @classmethod
    def validate_cache_redis_url(cls, value: SecretStr) -> SecretStr:
        url = value.get_secret_value().strip()
        if not url:
            return SecretStr(url)
        parts = urlsplit(url)
        if parts.scheme == "unix":
            # The socket path follows the credentials, so a raw reserved
            # character in the password moves its tail, `@` included, into the
            # path, query or fragment - and redis-py names the path it fails on.
            leaked = "@" in parts.path + parts.query + parts.fragment
            if not parts.path or leaked:
                raise ValueError(_INVALID_CACHE_REDIS_URL)
            return SecretStr(url)
        if parts.scheme not in ("redis", "rediss"):
            raise ValueError(
                "CACHE_REDIS_URL must be blank or a redis://, rediss:// or "
                "unix:// URL"
            )
        # A `/`, `#` or `?` left raw in the password ends the netloc early, and
        # redis-py then fails on a "port" made of the password, quoting it. The
        # same parse here fails first, with a message that quotes nothing.
        try:
            addressable = bool(parts.hostname) and parts.port != 0
        except ValueError:
            raise ValueError(_INVALID_CACHE_REDIS_URL) from None
        if not addressable:
            raise ValueError(_INVALID_CACHE_REDIS_URL)
        return SecretStr(url)

    @property
    def dedicated_redis_url(self) -> str | None:
        """
        The URL of the cache's own instance, or None while the cache runs on the
        application client - or is switched off, which needs no instance at all.
        """
        url = self.CACHE_REDIS_URL.get_secret_value()
        return url if url and self.CACHE_ENABLED else None


class SentryConfig(Section):
    SENTRY_DSN: str | None = None
    SENTRY_ENV: str = "development"
    SENTRY_ENABLED: bool = False


class HttpConfig(Section):
    # Sent on every outgoing request (src/core/http). Blank derives
    # "<project-name>/<VERSION>" from PROJECT_NAME and VERSION.
    HTTP_USER_AGENT: str = Field("", max_length=256)

    @field_validator("HTTP_USER_AGENT")
    @classmethod
    def reject_unprintable(cls, value: str) -> str:
        # A control character in a header is a request-splitting vector.
        if any(not " " <= character <= "~" for character in value):
            raise ValueError("HTTP_USER_AGENT must be printable ASCII")
        return value.strip()


class CookieConfig(Section):
    """Policy for auth cookies. Applied by TokenCookieResponder."""

    COOKIE_SECURE: bool = True
    COOKIE_SAMESITE: Literal["lax", "strict", "none"] = "lax"
    COOKIE_DOMAIN: str | None = None
    CSRF_SECRET_KEY: str = Field(min_length=SECRET_MIN_LENGTH)

    @field_validator("COOKIE_DOMAIN", mode="before")
    @classmethod
    def normalize_optional_domain(cls, value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, str) and value.strip() == "":
            return None
        return str(value)

    @model_validator(mode="after")
    def reject_samesite_none_without_secure(self) -> CookieConfig:
        """
        Fail startup on a combination browsers silently discard.

        A `SameSite=None` cookie without `Secure` is rejected by every modern
        browser, so the app would boot cleanly and then drop every auth cookie at
        the client with no server-side signal at all.
        """
        if self.COOKIE_SAMESITE == "none" and not self.COOKIE_SECURE:
            raise ValueError(
                "COOKIE_SAMESITE=none requires COOKIE_SECURE=true: browsers reject "
                "a SameSite=None cookie that is not Secure."
            )
        return self


class JWTConfig(Section):
    # A signing key shorter than the HMAC block size weakens HS256 and is almost
    # always a placeholder left over from .env.example.
    JWT_USER_SECRET_KEY: str = Field(min_length=SECRET_MIN_LENGTH)
    JWT_USER_VERIFY_SECRET_KEY: str = Field(min_length=SECRET_MIN_LENGTH)
    JWT_USER_RESET_PASSWORD_SECRET_KEY: str = Field(min_length=SECRET_MIN_LENGTH)

    ALGORITHM: Literal["HS256", "HS384", "HS512"]

    # Every token names who signed it (`iss`) and which product it is for
    # (`aud`); verification refuses a token missing either, signed by another
    # issuer, or whose `aud` (a string or a list) does not name this product.
    JWT_ISSUER: str = Field(min_length=1, max_length=64)
    JWT_AUDIENCE: str = Field(min_length=1, max_length=64)

    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(gt=0)
    REFRESH_TOKEN_EXPIRE_MINUTES: int = Field(gt=0)
    VERIFICATION_TOKEN_EXPIRE_MINUTES: int = Field(gt=0)
    RESET_PASSWORD_TOKEN_EXPIRE_MINUTES: int = Field(gt=0)

    # How long after a rotation a replay of the rotated-out refresh token is
    # answered with the pair that rotation handed out, as long as the refresh
    # token of that pair has not been rotated yet: the client lost the answer,
    # typically on a mobile network. 0 disables the window and makes every
    # replay a reuse that ends the session. The cost of the window: a thief who
    # replays inside it gets the same pair as the owner, and one who does so
    # after every rotation shares the session without being detected. The upper
    # bound only shortens the time a thief has after each rotation.
    REFRESH_TOKEN_REUSE_GRACE_SECONDS: int = Field(30, ge=0, le=60)

    @model_validator(mode="after")
    def reject_shared_secrets(self) -> JWTConfig:
        """A shared signing secret would let a token minted for one realm or one
        purpose pass the signature check of another, collapsing the isolation the
        separate key namespaces buy."""
        secret_fields = [
            name for name in type(self).model_fields if name.endswith("_SECRET_KEY")
        ]
        seen: dict[str, str] = {}
        for name in secret_fields:
            value = str(getattr(self, name))
            if value in seen:
                raise ValueError(f"{name} must differ from {seen[value]}")
            seen[value] = name
        return self


class PostgresConfig(Section):
    DB_ECHO: bool

    POSTGRES_USER: str
    POSTGRES_PASSWORD: str
    POSTGRES_HOST: str
    POSTGRES_PORT: int
    POSTGRES_DB: str

    DB_POOL_SIZE: int = Field(5, gt=0)
    DB_MAX_OVERFLOW: int = Field(2, ge=0)
    # Tasks pool size + overflow must cover --max-async-tasks on the worker
    # command (infra/docker-compose.yml): every concurrent task may hold a
    # session, and an undersized pool surfaces as pool_timeout errors.
    DB_TASKS_POOL_SIZE: int = Field(5, gt=0)
    DB_TASKS_MAX_OVERFLOW: int = Field(15, ge=0)
    # Server-side session limits for the API pool, sent as connection startup
    # parameters; 0 turns one off. A request whose code awaits something slow
    # inside an open transaction, or a query gone wrong, otherwise holds its
    # locks and its connection for as long as it likes. A transaction that
    # needs more time raises its own cap with set_local_statement_timeout.
    DB_STATEMENT_TIMEOUT_SECONDS: float = Field(30, ge=0)
    DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS: float = Field(60, ge=0)
    # The tasks pool runs batch jobs that cap their own statements, so it only
    # gets the idle-in-transaction limit, and a longer one.
    DB_TASKS_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS: float = Field(300, ge=0)

    @field_validator("POSTGRES_DB")
    @classmethod
    def reject_url_breaking_database_name(cls, value: str) -> str:
        # SQLAlchemy's make_url treats everything after '?' as the query string
        # and does not decode the database path segment, so a name with '?' can
        # be neither passed raw (truncated) nor percent-encoded (renamed).
        # Every other character survives make_url unchanged and is allowed.
        if "?" in value:
            raise ValueError(
                "POSTGRES_DB must not contain '?': such a name cannot be "
                "represented in a database URL"
            )
        return value

    @property
    def dsn_async(self) -> str:
        # quote(safe="") because generated credentials routinely contain @ / % :
        # and every URL parser downstream would silently misread the DSN.
        return (
            f"postgresql+asyncpg://"
            f"{quote(self.POSTGRES_USER, safe='')}:"
            f"{quote(self.POSTGRES_PASSWORD, safe='')}@"
            f"{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/"
            f"{self.POSTGRES_DB}"
        )

    @property
    def dsn_sync(self) -> str:
        return (
            f"postgresql://"
            f"{quote(self.POSTGRES_USER, safe='')}:"
            f"{quote(self.POSTGRES_PASSWORD, safe='')}@"
            f"{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/"
            f"{self.POSTGRES_DB}"
        )


class AppConfig(Section):
    VERSION: str
    DEBUG: bool = False
    TESTING: bool = False

    # Read by loggers/ straight from os.environ, never through this field; it
    # stays here so startup and check_env keep requiring the key in .env.
    LOG_LEVEL: str

    # NoDecode: pydantic-settings would otherwise require strict JSON in the
    # env file; parse_list below accepts a comma/semicolon list too.
    CORS_ALLOWED_ORIGINS: Annotated[list[str], NoDecode] = Field([])
    CORS_ALLOWED_CREDENTIALS: bool = True
    CORS_ALLOWED_METHODS: Annotated[
        list[Annotated[str, StringConstraints(to_upper=True)]], NoDecode
    ] = Field(["*"])
    CORS_ALLOWED_HEADERS: Annotated[list[str], NoDecode] = Field(["*"])
    # A browser reads "*" as a literal name on a request with credentials.
    CORS_EXPOSE_HEADERS: Annotated[list[str], NoDecode] = Field(
        ["*", "Retry-After", "X-Request-ID"]
    )

    TRUST_PROXY_HEADERS: bool
    # Loopback plus the address range compose hands out on app-network
    # (infra/docker-compose.yml), which nginx always sits in. The range leaves
    # out the network's gateway on purpose: Docker forwards every published-port
    # connection it proxies, each IPv6 client included, from the gateway, so a
    # trusted gateway lets any such client forge X-Forwarded-For.
    TRUST_PROXY_HOSTS: Annotated[list[str], NoDecode] = Field(
        ["127.0.0.1", "::1", "172.30.0.128/25"]
    )

    PROJECT_NAME: str

    # Origin of the front-end that receives users arriving from an email. Links
    # are built from it and never from the request, because Host is client input
    # and a reset link pointed at another domain hands over the account.
    PUBLIC_BASE_URL: str
    EMAIL_VERIFY_PATH: str = "/verify-email"
    PASSWORD_RESET_PATH: str = "/reset-password"

    # Interactive docs stay open in DEBUG. Outside it they are served only when
    # both credentials are set; unset means the app publishes no docs at all.
    DOCS_USERNAME: str = ""
    DOCS_PASSWORD: str = ""

    @field_validator(
        "CORS_ALLOWED_ORIGINS",
        "CORS_ALLOWED_METHODS",
        "CORS_ALLOWED_HEADERS",
        "CORS_EXPOSE_HEADERS",
        "TRUST_PROXY_HOSTS",
        mode="before",
    )
    @classmethod
    def parse_list(cls, v: Any) -> list[str]:
        """A JSON list, or items separated by commas or semicolons."""
        if isinstance(v, list):
            return v
        if v.strip().startswith("["):
            try:
                parsed = json.loads(v)
            except json.JSONDecodeError:
                parsed = None
            if not isinstance(parsed, list) or not all(
                isinstance(item, str) for item in parsed
            ):
                raise ValueError(
                    'starts with "[" and is not a JSON list of strings: write '
                    '["a","b"] with double quotes, or a,b'
                )
            return [item.strip() for item in parsed]
        sep = "," if "," in v else ";"
        return [item.strip() for item in v.split(sep) if item.strip()]

    @field_validator("CORS_ALLOWED_ORIGINS")
    @classmethod
    def reject_what_no_browser_sends(cls, origins: list[str]) -> list[str]:
        """Origins are compared as text, so any other spelling allows nobody and
        nothing says so."""
        for position, origin in enumerate(origins, start=1):
            if origin not in ("*", "null") and not _is_origin(origin):
                raise ValueError(
                    f"entry {position} is not an origin as a browser sends it: "
                    "scheme://host or scheme://host:port in lowercase, without a "
                    "path, a trailing slash, a wildcard or the default port"
                )
        return origins

    @field_validator("PUBLIC_BASE_URL")
    @classmethod
    def validate_public_base_url(cls, value: str) -> str:
        url = value.strip().rstrip("/")
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(
                "PUBLIC_BASE_URL must be an absolute http(s) URL, "
                "for example https://app.example.com"
            )
        if any(char.isspace() for char in url):
            raise ValueError("PUBLIC_BASE_URL must not contain whitespace")
        if parsed.query or parsed.fragment:
            raise ValueError(
                "PUBLIC_BASE_URL must be an origin with an optional path, "
                "without a query string or a fragment: the token is appended "
                "to it as a query parameter"
            )
        return url

    @field_validator("EMAIL_VERIFY_PATH", "PASSWORD_RESET_PATH")
    @classmethod
    def normalize_public_path(cls, value: str) -> str:
        return "/" + value.strip().lstrip("/")

    @model_validator(mode="after")
    def reject_wildcard_origin_with_credentials(self) -> AppConfig:
        """
        Fail startup on the combination that opens the API to every site.

        Starlette answers a wildcard allowlist by echoing the request's own
        Origin back, so paired with allow_credentials any third-party page can
        make credentialed cross-origin calls and read the responses. "null" is
        the same hole wearing a different hat: a sandboxed iframe or a data:
        document sends `Origin: null`, and any page can open one.
        """
        unsafe = {"*", "null"} & {
            origin.strip().lower() for origin in self.CORS_ALLOWED_ORIGINS
        }
        if unsafe and self.CORS_ALLOWED_CREDENTIALS:
            raise ValueError(
                f"CORS_ALLOWED_ORIGINS={sorted(unsafe)[0]} cannot be combined "
                "with CORS_ALLOWED_CREDENTIALS=true: list the front-end origins "
                "explicitly, or turn credentials off."
            )
        return self

    @model_validator(mode="after")
    def reject_wildcard_proxy_trust(self) -> AppConfig:
        """
        Fail startup when every proxy hop, or a range that wide, is trusted.

        With a wildcard nothing in the forwarded chain is attacker-free, so the
        resolver has no honest end to start from and the rate limiter ends up
        keyed by a value the caller writes. `0.0.0.0/0` and `::/0` are that
        wildcard spelled as a range, so a range wider than the prefix floor is
        refused too. List the edge addresses or ranges instead - for a CDN, the
        published ranges of that CDN.
        """
        if "*" in [host.strip() for host in self.TRUST_PROXY_HOSTS]:
            raise ValueError(
                "TRUST_PROXY_HOSTS=* would trust the whole X-Forwarded-For "
                "chain, which lets any caller pick their own rate-limit "
                "identity: list the proxy addresses or CIDR ranges instead."
            )
        if too_wide := too_wide_trusted_networks(self.TRUST_PROXY_HOSTS):
            raise ValueError(
                f"TRUST_PROXY_HOSTS entries {', '.join(too_wide)} are wider than "
                f"/{MIN_TRUSTED_IPV4_PREFIX} (IPv4) or /{MIN_TRUSTED_IPV6_PREFIX} "
                "(IPv6) and would trust hops any caller controls: list the "
                "proxy addresses or narrower ranges instead."
            )
        if unmatchable := unmatchable_trusted_hosts(self.TRUST_PROXY_HOSTS):
            raise ValueError(
                f"TRUST_PROXY_HOSTS entries number {unmatchable} match no proxy: "
                "list IP addresses or CIDR ranges without a port, and an "
                "IPv4 one as 10.0.0.5, not ::ffff:10.0.0.5."
            )
        return self

    @model_validator(mode="after")
    def validate_docs_credentials(self) -> AppConfig:
        """
        Keep the docs password brute-force resistant, or absent.

        Both blank means the docs are simply not published, which is a valid
        choice. Once they are published, the password is the only thing in
        front of a full map of the API, so it answers to the same minimum as
        every other secret. HTTP Basic transports credentials as base64 of a
        latin-1 string and FastAPI decodes them as ASCII, so a non-ASCII
        password would lock the operator out with no way to tell why.
        """
        if not (self.DOCS_USERNAME or self.DOCS_PASSWORD):
            return self

        if not (self.DOCS_USERNAME and self.DOCS_PASSWORD):
            raise ValueError(
                "DOCS_USERNAME and DOCS_PASSWORD must both be set to publish "
                "the docs, or both be empty to keep them unpublished."
            )
        if len(self.DOCS_PASSWORD) < SECRET_MIN_LENGTH:
            raise ValueError(
                f"DOCS_PASSWORD must be at least {SECRET_MIN_LENGTH} characters"
            )
        if not (self.DOCS_USERNAME.isascii() and self.DOCS_PASSWORD.isascii()):
            raise ValueError("DOCS_USERNAME and DOCS_PASSWORD must be ASCII-only")
        return self


class Config(BaseModel):
    app: AppConfig
    s3: S3Config
    jwt: JWTConfig
    redis: RedisConfig
    cache: CacheConfig
    sentry: SentryConfig
    http: HttpConfig
    cookie: CookieConfig
    postgres: PostgresConfig
    broadcasting: BroadcastingConfig

    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)


@lru_cache
def get_settings() -> Config:
    """
    Cached settings factory. Override in tests via monkeypatching or dependency
    overrides; a test that changes the environment must call
    `get_settings.cache_clear()`.

    The env file is chosen per call rather than pinned on the models, so that
    flipping TESTING (and clearing the cache) reloads from the other file.
    Environment variables win over the file, as they must in a deploy.
    """
    env_file = ".env.test" if os.getenv("TESTING") == "true" else ".env"
    return Config(
        app=AppConfig(_env_file=env_file),
        s3=S3Config(_env_file=env_file),
        jwt=JWTConfig(_env_file=env_file),
        redis=RedisConfig(_env_file=env_file),
        cache=CacheConfig(_env_file=env_file),
        sentry=SentryConfig(_env_file=env_file),
        http=HttpConfig(_env_file=env_file),
        cookie=CookieConfig(_env_file=env_file),
        postgres=PostgresConfig(_env_file=env_file),
        broadcasting=BroadcastingConfig(_env_file=env_file),
    )


config = get_settings()
