from collections.abc import Iterator
import json
from pathlib import Path
from typing import Any, get_args

from pydantic import BaseModel, ValidationError
import pytest
from redis.connection import parse_url
from sqlalchemy.engine import make_url

from src.main.config import (
    AppConfig,
    CacheConfig,
    Config,
    JWTConfig,
    PostgresConfig,
    RedisConfig,
    S3Config,
)


def _base_jwt_config_data() -> dict[str, object]:
    return {
        "JWT_USER_SECRET_KEY": "unit-test-user-secret-key-long-enough",
        "JWT_USER_VERIFY_SECRET_KEY": "unit-test-verify-secret-key-long-enough",
        "JWT_USER_RESET_PASSWORD_SECRET_KEY": "unit-test-reset-secret-key-long-enough",
        "ALGORITHM": "HS256",
        "JWT_ISSUER": "unit-test",
        "JWT_AUDIENCE": "unit-test",
        "ACCESS_TOKEN_EXPIRE_MINUTES": 15,
        "REFRESH_TOKEN_EXPIRE_MINUTES": 129_600,
        "VERIFICATION_TOKEN_EXPIRE_MINUTES": 180,
        "RESET_PASSWORD_TOKEN_EXPIRE_MINUTES": 180,
    }


def _base_app_config_data() -> dict[str, object]:
    return {
        "VERSION": "1.0.0",
        "DEBUG": False,
        "LOG_LEVEL": "INFO",
        "CORS_ALLOWED_ORIGINS": "https://app.example.com",
        "CORS_ALLOWED_CREDENTIALS": True,
        "CORS_ALLOWED_METHODS": "*",
        "CORS_ALLOWED_HEADERS": "*",
        "CORS_EXPOSE_HEADERS": "*",
        "TRUST_PROXY_HEADERS": "true",
        "PROJECT_NAME": "app",
        "PUBLIC_BASE_URL": "https://app.example.com",
    }


def test_a_browser_can_read_the_headers_a_client_acts_on() -> None:
    """With credentials `*` is a literal name, so each header is listed: without its
    request id a front end cannot say which request failed."""
    example = Path(__file__).parents[4] / ".env.example"
    [exposed] = [
        json.loads(line.partition("=")[2])
        for line in example.read_text().splitlines()
        if line.startswith("CORS_EXPOSE_HEADERS=")
    ]

    assert {"Retry-After", "X-Request-ID"} <= set(exposed)
    assert AppConfig.model_fields["CORS_EXPOSE_HEADERS"].default == exposed


def test_parse_cors_list_json_string() -> None:
    data = _base_app_config_data()
    data["CORS_ALLOWED_ORIGINS"] = '["https://a.com", "https://b.com"]'

    app_config = AppConfig(**data)

    assert app_config.CORS_ALLOWED_ORIGINS == ["https://a.com", "https://b.com"]


def test_parse_cors_list_semicolon_delimiter() -> None:
    data = _base_app_config_data()
    data["CORS_ALLOWED_METHODS"] = "GET;POST;PUT"

    app_config = AppConfig(**data)

    assert app_config.CORS_ALLOWED_METHODS == ["GET", "POST", "PUT"]


def test_cors_methods_are_read_in_any_case() -> None:
    """Starlette compares them as text, and a browser sends `GET`."""
    data = _base_app_config_data()
    data["CORS_ALLOWED_METHODS"] = "get,Patch,*"

    assert AppConfig(**data).CORS_ALLOWED_METHODS == ["GET", "PATCH", "*"]


def test_parse_trust_proxy_hosts_json_string() -> None:
    data = _base_app_config_data()
    data["TRUST_PROXY_HOSTS"] = '["127.0.0.1", "::1", "10.0.0.0/8"]'

    app_config = AppConfig(**data)

    assert app_config.TRUST_PROXY_HOSTS == ["127.0.0.1", "::1", "10.0.0.0/8"]


def test_app_config_reads_cors_allowed_credentials_flag() -> None:
    data = _base_app_config_data()
    data["CORS_ALLOWED_CREDENTIALS"] = False

    app_config = AppConfig(**data)

    assert app_config.CORS_ALLOWED_CREDENTIALS is False


def test_app_config_defaults_to_no_cors_origins() -> None:
    data = _base_app_config_data()
    del data["CORS_ALLOWED_ORIGINS"]

    app_config = AppConfig(**data)

    assert app_config.CORS_ALLOWED_ORIGINS == []


def test_app_config_rejects_wildcard_origin_with_credentials() -> None:
    # Starlette echoes back any Origin when this pair is set, which turns every
    # third-party page into an authenticated client of this API.
    data = _base_app_config_data()
    data["CORS_ALLOWED_ORIGINS"] = "*"
    data["CORS_ALLOWED_CREDENTIALS"] = True

    with pytest.raises(ValueError, match="CORS_ALLOWED_ORIGINS=\\*"):
        AppConfig(**data)


def test_app_config_rejects_wildcard_among_explicit_origins_with_credentials() -> None:
    data = _base_app_config_data()
    data["CORS_ALLOWED_ORIGINS"] = "https://app.example.com,*"
    data["CORS_ALLOWED_CREDENTIALS"] = True

    with pytest.raises(ValueError, match="CORS_ALLOWED_ORIGINS=\\*"):
        AppConfig(**data)


def test_app_config_allows_wildcard_origin_without_credentials() -> None:
    data = _base_app_config_data()
    data["CORS_ALLOWED_ORIGINS"] = "*"
    data["CORS_ALLOWED_CREDENTIALS"] = False

    app_config = AppConfig(**data)

    assert app_config.CORS_ALLOWED_ORIGINS == ["*"]


@pytest.mark.parametrize("name", ["CORS_ALLOWED_ORIGINS", "TRUST_PROXY_HOSTS"])
@pytest.mark.parametrize(
    "value",
    ["['10.0.0.1']", '["10.0.0.1",]', '["10.0.0.1"', "[10.0.0.1]", "[1]", " [ "],
)
def test_a_value_that_only_looks_like_a_json_list_fails_startup(
    name: str, value: str
) -> None:
    """Split at the commas instead, it became entries that match nothing."""
    data = {**_base_app_config_data(), name: value}

    with pytest.raises(ValidationError, match="is not a JSON list") as caught:
        AppConfig(**data)

    assert name in str(caught.value)


@pytest.mark.parametrize(
    "origin",
    [
        "https://app.example.com",
        "http://localhost:3000",
        "http://[::1]:3000",
        "https://xn--e1afmkfd.example",
        "capacitor://localhost",
    ],
)
def test_an_origin_as_a_browser_sends_it_is_accepted(origin: str) -> None:
    data = {**_base_app_config_data(), "CORS_ALLOWED_ORIGINS": origin}

    assert AppConfig(**data).CORS_ALLOWED_ORIGINS == [origin]


@pytest.mark.parametrize(
    "origin",
    [
        "https://app.example.com/",
        "https://app.example.com/login",
        "https://app.example.com?x=1",
        "app.example.com",
        "https://App.example.com",
        "https://*.example.com",
        "https://user:pass@app.example.com",
        "https://app.example.com:443",
        "http://app.example.com:80",
        "http://app.example.com:99999",
        "https://a.example https://b.example",
        "https://пример.example",
        "'https://app.example.com'",
        "https://app.example.com\n",
    ],
)
@pytest.mark.parametrize("credentials", [True, False])
def test_an_origin_no_browser_sends_fails_startup(
    origin: str, credentials: bool
) -> None:
    """Starlette compares text, so each of these allowed nobody in silence."""
    data = _base_app_config_data()
    data["CORS_ALLOWED_ORIGINS"] = ["https://ok.example.com", origin]
    data["CORS_ALLOWED_CREDENTIALS"] = credentials

    with pytest.raises(ValidationError, match="entry 2 is not an origin"):
        AppConfig(**data)


@pytest.mark.parametrize(
    "entry",
    [
        "nginx",
        "10.0.0.256",
        "'10.0.0.1'",
        "::ffff:10.0.0.1",
        "::ffff:10.0.0.0/104",
        "::ffff:0:0/96",
        "10.0.0.5:80",
        "",
    ],
)
def test_a_proxy_entry_that_matches_nothing_fails_startup(entry: str) -> None:
    """Every client then shares the proxy's own address, and one rate limit."""
    data = {**_base_app_config_data(), "TRUST_PROXY_HOSTS": ["127.0.0.1", entry]}

    with pytest.raises(
        ValidationError, match=r"TRUST_PROXY_HOSTS entries number \[2\]"
    ):
        AppConfig(**data)


def _sections(annotation: Any) -> Iterator[type[BaseModel]]:
    """Every model reachable from the fields of `annotation`."""
    for argument in get_args(annotation):
        yield from _sections(argument)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield annotation
        for field in annotation.model_fields.values():
            yield from _sections(field.annotation)


SECTIONS = list(dict.fromkeys(_sections(Config)))


@pytest.mark.parametrize("section", SECTIONS, ids=lambda section: section.__name__)
def test_a_startup_error_names_the_setting_and_never_its_value(
    section: type[BaseModel],
) -> None:
    """It is printed into the deploy log, and a refused value is often a password."""
    assert section.model_config.get("hide_input_in_errors") is True

    secret = "hunter2"
    with pytest.raises(ValidationError) as caught:
        section.model_validate(dict.fromkeys(section.model_fields, [{secret: secret}]))

    named = {str(error["loc"][0]) for error in caught.value.errors()}
    assert named
    assert all(name in str(caught.value) for name in named)
    assert secret not in str(caught.value)


def test_every_section_is_walked() -> None:
    assert {Config, AppConfig, JWTConfig, PostgresConfig, RedisConfig} <= set(SECTIONS)
    assert len(SECTIONS) == len(Config.model_fields) + 1


def test_cache_config_defaults() -> None:
    cache_config = CacheConfig()

    assert cache_config.CACHE_ENABLED is True
    assert cache_config.CACHE_DEFAULT_TTL == 60
    assert cache_config.CACHE_KEY_PREFIX == "cache"


def test_cache_redis_url_is_blank_by_default() -> None:
    assert CacheConfig().CACHE_REDIS_URL.get_secret_value() == ""


def test_cache_redis_url_accepts_a_redis_url() -> None:
    config = CacheConfig(CACHE_REDIS_URL="rediss://:pw@cache.internal:6380/0")

    assert config.CACHE_REDIS_URL.get_secret_value().startswith("rediss://")


def test_cache_redis_url_error_does_not_echo_the_url() -> None:
    # The URL carries the instance password; a startup failure that printed it
    # would leak it into deploy logs.
    with pytest.raises(ValidationError) as error:
        CacheConfig(CACHE_REDIS_URL="http://:hunter2-secret@cache.internal:6379/0")

    assert "hunter2-secret" not in str(error.value)
    assert "CACHE_REDIS_URL" in str(error.value)


@pytest.mark.parametrize(
    "url",
    [
        "redis://:Ab3/xYz9+Q==@cache.internal:6379/0",
        "redis://:Ab3#xYz9@cache.internal:6379/0",
        "redis://:Ab3?xYz9@cache.internal:6379/0",
    ],
)
def test_cache_redis_url_with_an_unencoded_password_fails_without_echoing_it(
    url: str,
) -> None:
    # redis-py would split such a URL at the reserved character and fail on a
    # "port" made of the password, printing it into the deploy log.
    with pytest.raises(ValidationError) as error:
        CacheConfig(CACHE_REDIS_URL=url)

    assert "xYz9" not in str(error.value)
    assert "Ab3" not in str(error.value)
    assert "percent-encode the password" in str(error.value)


def test_cache_redis_url_requires_a_host() -> None:
    with pytest.raises(ValidationError):
        CacheConfig(CACHE_REDIS_URL="redis:///0")


def test_cache_redis_url_accepts_a_percent_encoded_password() -> None:
    url = "redis://:Ab3%2FxYz9%2BQ%3D%3D@cache.internal:6379/0"

    assert CacheConfig(CACHE_REDIS_URL=url).CACHE_REDIS_URL.get_secret_value() == url


def test_cache_redis_url_accepts_a_unix_socket() -> None:
    url = "unix:///run/redis/cache.sock?db=0"

    assert CacheConfig(CACHE_REDIS_URL=url).CACHE_REDIS_URL.get_secret_value() == url


@pytest.mark.parametrize(
    "url",
    [
        "unix://:Ab3/xYz9@/run/redis/cache.sock?db=0",
        "unix://:Ab3?xYz9@/run/redis/cache.sock",
        "unix://:Ab3#xYz9@/run/redis/cache.sock",
    ],
)
def test_cache_redis_unix_url_with_an_unencoded_password_fails_without_echoing_it(
    url: str,
) -> None:
    # The password tail lands in the socket path, which redis-py prints when the
    # connection fails.
    with pytest.raises(ValidationError) as error:
        CacheConfig(CACHE_REDIS_URL=url)

    assert "xYz9" not in str(error.value)
    assert "percent-encode the password" in str(error.value)


def test_cache_redis_unix_url_requires_a_socket_path() -> None:
    with pytest.raises(ValidationError):
        CacheConfig(CACHE_REDIS_URL="unix://?db=0")


def test_cache_redis_unix_url_accepts_a_percent_encoded_password() -> None:
    url = "unix://:Ab3%2FxYz9%40@/run/redis/cache.sock?db=0"

    assert CacheConfig(CACHE_REDIS_URL=url).CACHE_REDIS_URL.get_secret_value() == url


def test_jwt_config_rejects_short_secret() -> None:
    with pytest.raises(ValidationError):
        JWTConfig(**{**_base_jwt_config_data(), "JWT_USER_SECRET_KEY": "too-short"})


def test_jwt_config_rejects_unknown_algorithm() -> None:
    with pytest.raises(ValidationError):
        JWTConfig(**{**_base_jwt_config_data(), "ALGORITHM": "none"})


@pytest.mark.parametrize("field", ["JWT_ISSUER", "JWT_AUDIENCE"])
def test_jwt_config_rejects_a_blank_token_name(field: str) -> None:
    """A blank `aud` would let a token of any product sharing the secret in."""
    with pytest.raises(ValidationError):
        JWTConfig(**{**_base_jwt_config_data(), field: ""})


@pytest.mark.parametrize("algorithm", ["HS256", "HS384", "HS512"])
def test_jwt_config_accepts_allowlisted_algorithms(algorithm: str) -> None:
    jwt_config = JWTConfig(**{**_base_jwt_config_data(), "ALGORITHM": algorithm})

    assert jwt_config.ALGORITHM == algorithm


def test_app_config_ships_no_docs_credentials_by_default() -> None:
    app_config = AppConfig(**_base_app_config_data())

    assert app_config.DOCS_USERNAME == ""
    assert app_config.DOCS_PASSWORD == ""


def test_app_config_requires_public_base_url() -> None:
    data = _base_app_config_data()
    del data["PUBLIC_BASE_URL"]

    with pytest.raises(ValidationError):
        AppConfig(**data)


def test_app_config_rejects_public_base_url_without_scheme() -> None:
    data = _base_app_config_data()
    data["PUBLIC_BASE_URL"] = "app.example.com"

    with pytest.raises(ValueError, match="absolute http\\(s\\) URL"):
        AppConfig(**data)


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("https://", id="scheme-only"),
        pytest.param("https:///path", id="empty-host"),
        pytest.param("//app.example.com", id="scheme-relative"),
        pytest.param("javascript:alert(1)", id="javascript"),
        pytest.param("http:// app.example.com", id="whitespace"),
    ],
)
def test_app_config_rejects_unusable_public_base_url(url: str) -> None:
    data = _base_app_config_data()
    data["PUBLIC_BASE_URL"] = url

    with pytest.raises(ValidationError):
        AppConfig(**data)


def test_app_config_rejects_public_base_url_carrying_a_query() -> None:
    """The token is appended as a query parameter, so a base with one is broken."""
    data = _base_app_config_data()
    data["PUBLIC_BASE_URL"] = "https://app.example.com?utm=email"

    with pytest.raises(ValueError, match="without a query string"):
        AppConfig(**data)


def test_app_config_rejects_null_origin_with_credentials() -> None:
    """
    `Origin: null` is what a sandboxed iframe or a data: document sends, and any
    page can open one - allowing it with credentials is the wildcard hole again.
    """
    data = _base_app_config_data()
    data["CORS_ALLOWED_ORIGINS"] = "null"

    with pytest.raises(ValueError, match="CORS_ALLOWED_ORIGINS"):
        AppConfig(**data)


def test_app_config_rejects_wildcard_proxy_trust() -> None:
    data = _base_app_config_data()
    data["TRUST_PROXY_HOSTS"] = "*"

    with pytest.raises(ValueError, match="TRUST_PROXY_HOSTS"):
        AppConfig(**data)


@pytest.mark.parametrize("entry", ["0.0.0.0/0", "::/0", "64.0.0.0/2"])
def test_app_config_rejects_a_proxy_range_that_trusts_everyone(entry: str) -> None:
    data = _base_app_config_data()
    data["TRUST_PROXY_HOSTS"] = f"127.0.0.1,{entry}"

    with pytest.raises(ValueError, match="TRUST_PROXY_HOSTS"):
        AppConfig(**data)


def test_app_config_accepts_explicit_proxy_ranges() -> None:
    data = _base_app_config_data()
    data["TRUST_PROXY_HOSTS"] = "10.0.0.0/8,172.16.0.0/12"

    app_config = AppConfig(**data)

    assert app_config.TRUST_PROXY_HOSTS == ["10.0.0.0/8", "172.16.0.0/12"]


def test_app_config_rejects_a_short_docs_password() -> None:
    data = _base_app_config_data()
    data["DOCS_USERNAME"] = "docs"
    data["DOCS_PASSWORD"] = "admin"

    with pytest.raises(ValueError, match="DOCS_PASSWORD"):
        AppConfig(**data)


def test_app_config_rejects_a_non_ascii_docs_password() -> None:
    """
    HTTP Basic reaches FastAPI as ASCII, so a non-ASCII password would lock the
    operator out with a plain 401 and no way to tell why.
    """
    data = _base_app_config_data()
    data["DOCS_USERNAME"] = "docs"
    data["DOCS_PASSWORD"] = "пароль-длиннее-тридцати-двух-символов"

    with pytest.raises(ValueError, match="ASCII-only"):
        AppConfig(**data)


def test_app_config_rejects_half_configured_docs_credentials() -> None:
    data = _base_app_config_data()
    data["DOCS_PASSWORD"] = "docs-password-long-enough-to-pass"

    with pytest.raises(ValueError, match="both be empty"):
        AppConfig(**data)


def test_app_config_accepts_full_docs_credentials() -> None:
    data = _base_app_config_data()
    data["DOCS_USERNAME"] = "docs"
    data["DOCS_PASSWORD"] = "docs-password-long-enough-to-pass"

    app_config = AppConfig(**data)

    assert app_config.DOCS_USERNAME == "docs"


def test_app_config_normalizes_public_base_url_and_paths() -> None:
    data = _base_app_config_data()
    data["PUBLIC_BASE_URL"] = "https://app.example.com/"
    data["EMAIL_VERIFY_PATH"] = "confirm-email"

    app_config = AppConfig(**data)

    assert app_config.PUBLIC_BASE_URL == "https://app.example.com"
    assert app_config.EMAIL_VERIFY_PATH == "/confirm-email"
    assert app_config.PASSWORD_RESET_PATH == "/reset-password"


def test_s3_disabled_needs_no_credentials() -> None:
    assert S3Config().S3_ENABLED is False  # no env → still constructs


def test_s3_enabled_requires_credentials() -> None:
    with pytest.raises(ValidationError, match="S3_ENABLED=true requires"):
        S3Config(S3_ENABLED=True, S3_BUCKET_NAME="b")  # missing the rest


def test_a_link_lifetime_s3_cannot_sign_stops_the_start() -> None:
    with pytest.raises(ValidationError, match="S3_PRE_SIGNED_URL_SECONDS"):
        S3Config(S3_PRE_SIGNED_URL_SECONDS=604801)


def test_redis_dsn_escapes_special_characters_in_password() -> None:
    raw_password = "p@ss/word%:x"
    redis_config = RedisConfig(
        REDIS_HOST="redis-host",
        REDIS_PORT=6379,
        REDIS_PASSWORD=raw_password,
        REDIS_DATABASE="0",
    )

    parsed = parse_url(redis_config.dsn)

    assert parsed["password"] == raw_password
    assert parsed["host"] == "redis-host"
    assert parsed["db"] == 0


def test_postgres_dsn_escapes_special_characters_in_credentials() -> None:
    raw_password = "p@ss/word%:x"
    postgres_config = PostgresConfig(
        DB_ECHO=False,
        POSTGRES_USER="app:user",
        POSTGRES_PASSWORD=raw_password,
        POSTGRES_HOST="db-host",
        POSTGRES_PORT=5432,
        POSTGRES_DB="app",
    )

    for dsn in (postgres_config.dsn_async, postgres_config.dsn_sync):
        url = make_url(dsn)
        assert url.username == "app:user"
        assert url.password == raw_password
        assert url.host == "db-host"
        assert url.database == "app"


def test_postgres_rejects_question_mark_in_database_name() -> None:
    # make_url truncates the database at '?' (query string) and does not decode
    # the path segment, so the name can be neither passed raw nor encoded.
    with pytest.raises(ValidationError, match="POSTGRES_DB"):
        PostgresConfig(
            DB_ECHO=False,
            POSTGRES_USER="app",
            POSTGRES_PASSWORD="secret",
            POSTGRES_HOST="db-host",
            POSTGRES_PORT=5432,
            POSTGRES_DB="app?x",
        )


@pytest.mark.parametrize("odd_name", ["app/db", "app#1", "a@b", "a:b", "a b"])
def test_postgres_allows_database_names_make_url_preserves(odd_name: str) -> None:
    postgres_config = PostgresConfig(
        DB_ECHO=False,
        POSTGRES_USER="app",
        POSTGRES_PASSWORD="secret",
        POSTGRES_HOST="db-host",
        POSTGRES_PORT=5432,
        POSTGRES_DB=odd_name,
    )

    for dsn in (postgres_config.dsn_async, postgres_config.dsn_sync):
        assert make_url(dsn).database == odd_name


def test_postgres_pool_sizes_default_and_validate() -> None:
    postgres_config = PostgresConfig(
        DB_ECHO=False,
        POSTGRES_USER="app",
        POSTGRES_PASSWORD="secret",
        POSTGRES_HOST="db-host",
        POSTGRES_PORT=5432,
        POSTGRES_DB="app",
    )

    assert postgres_config.DB_POOL_SIZE == 5
    assert postgres_config.DB_MAX_OVERFLOW == 2
    assert postgres_config.DB_TASKS_POOL_SIZE == 5
    assert postgres_config.DB_TASKS_MAX_OVERFLOW == 15

    with pytest.raises(ValidationError):
        PostgresConfig(
            DB_ECHO=False,
            POSTGRES_USER="app",
            POSTGRES_PASSWORD="secret",
            POSTGRES_HOST="db-host",
            POSTGRES_PORT=5432,
            POSTGRES_DB="app",
            DB_POOL_SIZE=0,
        )


def _jwt_config_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "JWT_USER_SECRET_KEY": "a" * 32,
        "JWT_USER_VERIFY_SECRET_KEY": "b" * 32,
        "JWT_USER_RESET_PASSWORD_SECRET_KEY": "c" * 32,
        "ALGORITHM": "HS256",
        "JWT_ISSUER": "unit-test",
        "JWT_AUDIENCE": "unit-test",
        "ACCESS_TOKEN_EXPIRE_MINUTES": 15,
        "REFRESH_TOKEN_EXPIRE_MINUTES": 60,
        "VERIFICATION_TOKEN_EXPIRE_MINUTES": 60,
        "RESET_PASSWORD_TOKEN_EXPIRE_MINUTES": 30,
    }
    payload.update(overrides)
    return payload


def test_distinct_jwt_secrets_are_accepted() -> None:
    assert JWTConfig(**_jwt_config_payload()).ALGORITHM == "HS256"


def test_two_equal_jwt_secrets_are_rejected() -> None:
    payload = _jwt_config_payload(JWT_USER_VERIFY_SECRET_KEY="a" * 32)

    with pytest.raises(ValidationError, match="must differ"):
        JWTConfig(**payload)
