from __future__ import annotations

from ipaddress import IPv4Network, IPv6Network, ip_network
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlparse

# Keys carrying credentials. A value here that still equals the one in
# .env.example is a secret published in the repository. Anchored at the end on
# purpose: an unanchored "TOKEN" or "PASSWORD" also matches
# ACCESS_TOKEN_EXPIRE_MINUTES and RESET_PASSWORD_TOKEN_EXPIRE_MINUTES, whose
# values are supposed to equal the example. PASS is pgBackRest's spelling
# (PGBACKREST_REPO1_CIPHER_PASS).
SECRET_KEY_PATTERN = re.compile(r"(PASSWORD|PASS|SECRET|TOKEN|DSN|KEY|KEY_ID)$")

# A bare address: a display name or a list gives a broken From header.
EMAIL_ADDRESS_PATTERN = re.compile(r"[^@\s<>,]+@[^@\s<>,]+")

# Placeholder suffix .env.example uses, checked separately so an edited
# .env.example cannot quietly turn the comparison above into a no-op.
PLACEHOLDER_MARKER = "-not-real"

# Every spelling pydantic accepts, not just the obvious ones: DEBUG=on parses
# as True and would otherwise walk past a check that only knows "true".
TRUTHY_VALUES = {"1", "true", "t", "y", "yes", "on"}
FALSY_VALUES = {"0", "false", "f", "n", "no", "off"}

# Settings whose example value is fine locally but never in a deploy, mapped to
# the boolean that is forbidden there.
FORBIDDEN_BOOLEANS = {
    "DEBUG": True,
    "TESTING": True,
    "VALIDATE_CERTS": False,
    "COOKIE_SECURE": False,
}

# URLs that must point somewhere the outside world can reach. A deploy that
# keeps the example value here mails every user a link to their own machine.
PUBLIC_URL_KEYS = ("PUBLIC_BASE_URL",)
CORS_ORIGINS_KEY = "CORS_ALLOWED_ORIGINS"
# The host of each origin, whatever separates them: the app takes a JSON list or one
# separated by commas or semicolons.
CORS_ORIGIN_HOST = re.compile(
    r"""://(?:[^\s,;/\[\]"'\\@]*@)?(\[[^\]]*\]|[^\s,;:/\[\]"'\\]+)"""
)

# The app's own rules for the two lists (src/main/config.py, src/core/proxy_headers.py).
CORS_CREDENTIALS_KEY = "CORS_ALLOWED_CREDENTIALS"
ORIGIN_PATTERN = re.compile(
    r"([a-z][a-z0-9+.-]*)://(?:[a-z0-9_.-]+|\[[0-9a-f:.]+\])(?::([1-9][0-9]{0,4}))?"
)
DEFAULT_PORTS = {"http": 80, "https": 443}
PROXY_HOSTS_KEY = "TRUST_PROXY_HOSTS"
IPV4_MAPPED = IPv6Network("::ffff:0:0/96")

# May not be blank on a deployed box. RESOURCE_PROFILE picks
# infra/resources/<profile>/; deploy.sh also refuses a name with no profile behind it.
RESOURCE_PROFILE_KEY = "RESOURCE_PROFILE"
REQUIRED_IN_DEPLOY_KEYS = (RESOURCE_PROFILE_KEY, "POSTGRES_PASSWORD", "REDIS_PASSWORD")

# The password stands in the command line of the redis service, which compose splits as
# a shell would: `a;b` starts Redis with the password `a` and without --maxmemory.
REDIS_PASSWORD_KEY = "REDIS_PASSWORD"  # nosec B105
REDIS_PASSWORD_FORBIDDEN = re.compile(r"""[\s"'`\\;&|<>()]""")

# No secrets, so nothing else tells them from a real value. Spelled out rather than
# read from .env.example, which a fork fills with its own.
EXAMPLE_MAIL_VALUES = {
    "EMAIL_USER": "user@gmail.com",
    "EMAIL_FROM_ADDRESS": "user@gmail.com",
    "EMAIL_FROM_NAME": "string",
}

# `make init-project` renames these to the project; a box still carrying the
# template's name accepts tokens of every other fork that skipped it too.
TOKEN_NAME_KEYS = ("JWT_ISSUER", "JWT_AUDIENCE")
TEMPLATE_PROJECT_NAME = "fastapi-template"

# get_s3_adapter refuses to build a client at all while S3 is disabled, so a
# placeholder credential sitting under this prefix costs nothing and should
# not fail the gate - only S3_ENABLED itself is checked in that state.
S3_KEY_PREFIX = "S3_"
S3_VERIFY_SSL_KEY = "S3_VERIFY_SSL"
EMAIL_TLS_KEYS = ("EMAIL_USE_TLS", "EMAIL_STARTTLS")
ACCESS_LIFETIME_KEY = "ACCESS_TOKEN_EXPIRE_MINUTES"
REFRESH_LIFETIME_KEY = "REFRESH_TOKEN_EXPIRE_MINUTES"
TOKEN_LIFETIME_KEYS = (
    ACCESS_LIFETIME_KEY,
    REFRESH_LIFETIME_KEY,
    "VERIFICATION_TOKEN_EXPIRE_MINUTES",
    "RESET_PASSWORD_TOKEN_EXPIRE_MINUTES",
)
# What pydantic reads as an int from a string: single underscores between
# digits and a fraction of zeros are fine, an exponent is not.
WHOLE_NUMBER_PATTERN = re.compile(r"\+?([0-9]+(?:_[0-9]+)*)(?:\.0+)?")
# The literals below are hostnames to match, not addresses to bind to, which is
# what the linters read them as.
LOCAL_HOSTNAMES = {"localhost", "::1", "::", "0.0.0.0"}  # noqa: S104 # nosec B104

ENV_FILE = Path(".env")
ENV_EXAMPLE_FILE = Path(".env.example")
# pgBackRest credentials, kept out of .env so the app, worker and scheduler
# never receive them: compose loads this file only into postgres and the backup
# sidecar. Read only while BACKUP_ENABLED is true.
BACKUP_ENV_FILE = Path(".env.backup")
BACKUP_ENV_EXAMPLE_FILE = Path(".env.backup.example")
BACKUP_FLAG_KEY = "BACKUP_ENABLED"
# Stays in .env: compose hands it to pgBackRest as archive-push-queue-max.
BACKUP_QUEUE_MAX_KEY = "BACKUP_ARCHIVE_QUEUE_MAX"
# The subset of pgBackRest 2.60's size syntax a person writes: digits, then an
# optional unit, case ignored, every unit binary (KB is KiB). pgBackRest refuses
# anything else at option parsing, so archive-push fails before its async process
# starts and nothing bounds the queue.
BACKUP_QUEUE_MAX_PATTERN = re.compile(
    r"^([0-9]+)(?:([kmgtp])(?:ib|b)?|b)?$", re.IGNORECASE
)
BACKUP_QUEUE_MAX_UNITS = {"k": 1, "m": 2, "g": 3, "t": 4, "p": 5}
# Below one WAL segment every segment is dropped; above 4PiB pgBackRest refuses.
BACKUP_QUEUE_MAX_RANGE = (16 * 1024**2, 4 * 1024**5)
BACKUP_FILE_REQUIRED_KEYS = (
    "PGBACKREST_REPO1_S3_BUCKET",
    "PGBACKREST_REPO1_S3_ENDPOINT",
    "PGBACKREST_REPO1_S3_REGION",
    "PGBACKREST_REPO1_S3_KEY",
    "PGBACKREST_REPO1_S3_KEY_SECRET",
    "PGBACKREST_REPO1_CIPHER_PASS",
    "BACKUP_HEARTBEAT_URL",
    "BACKUP_ARCHIVE_HEARTBEAT_URL",
    "BACKUP_EXPIRE_HEARTBEAT_URL",
)
# compose env_file, `docker run --env-file` and parse_value disagree on quotes,
# "$" interpolation and "#" comments, so a value carrying one of them would
# reach pgBackRest differently depending on who started it.
BACKUP_FORBIDDEN_CHARACTERS = "\"'$#"
BACKUP_ENDPOINT_KEY = "PGBACKREST_REPO1_S3_ENDPOINT"
BACKUP_CIPHER_PASS_KEY = "PGBACKREST_REPO1_CIPHER_PASS"  # nosec B105
# The runbook generates it with `openssl rand -hex 32`; a short or hand-typed
# passphrase is what encrypts every backup in the bucket.
BACKUP_CIPHER_PASS_PATTERN = re.compile(r"^[A-Za-z0-9]{32,}$")


# Compose's dotenv reader: a quoted value is what lies between its quotes, with
# nothing but a comment allowed after them; an unquoted value ends at the
# first "#" that follows whitespace. Reading it any other way lets
# `DEBUG=true # temp` reach as_bool as "true # temp", parse as neither boolean,
# and pass the gate while the container runs with DEBUG on.
DOUBLE_QUOTED_VALUE = re.compile(r'"((?:[^"\\]|\\.)*)"')
SINGLE_QUOTED_VALUE = re.compile(r"'((?:[^'\\]|\\.)*)'")
ESCAPED_CHARACTER = re.compile(r"\\(.)")
INLINE_COMMENT = re.compile(r"\s#")
# `$name` and `${name}` become that variable, usually nothing, and `$$` becomes `$`.
COMPOSE_EXPANSION = re.compile(r"\$[A-Za-z_{$]")
# What follows a backslash that compose rewrites in double quotes: the control
# characters, and `\0` with an octal code.
COMPOSE_REWRITTEN_ESCAPES = set("abfnrtv0")


def match_quoted(raw: str) -> tuple[re.Match[str] | None, str]:
    """The quoted value a raw one starts with, and the characters a backslash
    escapes in it."""
    value = raw.strip()
    if match := DOUBLE_QUOTED_VALUE.match(value):
        return match, '"$\\'
    return SINGLE_QUOTED_VALUE.match(value), "'"


def parse_value(raw: str) -> str:
    match, escapable = match_quoted(raw)
    if match:
        return ESCAPED_CHARACTER.sub(
            lambda escape: escape[1] if escape[1] in escapable else escape[0], match[1]
        )
    # Stripped before the split: in `KEY= # note` compose reads `# note` as the value.
    return INLINE_COMMENT.split(raw.strip(), maxsplit=1)[0].strip()


def parse_raw_text(text: str) -> dict[str, str]:
    """Values exactly as written, quotes and inline comments included."""
    entries: dict[str, str] = {}
    for line in text.strip().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        entries[key.strip()] = value
    return entries


def parse_raw_env(path: Path) -> dict[str, str]:
    return parse_raw_text(path.read_text())


def parse_values(raw_env: dict[str, str]) -> dict[str, str]:
    return {key: parse_value(raw) for key, raw in raw_env.items()}


def parse_env(path: Path) -> dict[str, str]:
    return parse_values(parse_raw_env(path))


def collect_quoting_problems(raw_env: dict[str, str]) -> list[str]:
    """Checks raw values (parse_raw_env): the containers would get another value than
    the one written, or compose would refuse the file and print the value."""
    problems = []
    for key, raw in sorted(raw_env.items()):
        value = raw.strip()
        match, _ = match_quoted(raw)
        rest = value[match.end() :].strip() if match else ""
        if (value[:1] in ("'", '"') and not match) or (rest and rest[0] != "#"):
            problems.append(
                f"{key} has an unclosed quote or text after the closing one"
            )
        elif value.startswith("'"):
            continue
        elif not match and value.startswith("#"):
            problems.append(
                f"{key} has a comment where its value goes, and compose reads it as "
                "the value: move it to a line of its own, or quote a value that "
                "starts with #"
            )
        elif match and COMPOSE_REWRITTEN_ESCAPES.intersection(
            ESCAPED_CHARACTER.findall(match[1])
        ):
            problems.append(
                f"{key} holds a backslash escape that compose turns into another "
                "character: put the value in single quotes"
            )
        # A backslash protects a $ in double quotes only.
        elif COMPOSE_EXPANSION.search(
            ESCAPED_CHARACTER.sub("_", match[1]) if match else parse_value(raw)
        ):
            problems.append(
                f"{key} holds a $ that compose expands: put the value in single quotes"
            )
    return problems


def as_bool(value: str) -> bool | None:
    """Parses a value the way pydantic would, or None when it is not a boolean."""
    normalized = value.strip().lower()
    if normalized in TRUTHY_VALUES:
        return True
    if normalized in FALSY_VALUES:
        return False
    return None


def as_positive_int(value: str) -> int | None:
    """Parses a value the way pydantic would, or None when it is not a positive int."""
    match = WHOLE_NUMBER_PATTERN.fullmatch(value.strip())
    return int(match.group(1)) or None if match else None


def points_at_localhost(value: str) -> bool:
    return is_local_hostname(urlparse(value.strip()).hostname or "")


def is_local_hostname(hostname: str) -> bool:
    hostname = hostname.lower().rstrip(".")
    return (
        hostname in LOCAL_HOSTNAMES
        or hostname.startswith("127.")
        or hostname.endswith(".localhost")
    )


def parse_app_list(value: str) -> list[str] | None:
    """The items the app reads from a list setting; None for what it refuses."""
    if value.strip().startswith("["):
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        if not isinstance(parsed, list) or not all(
            isinstance(item, str) for item in parsed
        ):
            return None
        return [item.strip() for item in parsed]
    separator = "," if "," in value else ";"
    return [item.strip() for item in value.split(separator) if item.strip()]


def is_origin(value: str) -> bool:
    match = ORIGIN_PATTERN.fullmatch(value)
    if match is None:
        return False
    port = int(match[2] or 0)
    return port <= 65535 and port != DEFAULT_PORTS.get(match[1])


def is_trustable_proxy(value: str) -> bool:
    try:
        network = ip_network(value, strict=False)
    except ValueError:
        return False
    if isinstance(network, IPv4Network):
        return network.prefixlen >= 8
    return network.prefixlen >= 32 and not network.subnet_of(IPV4_MAPPED)


def find_list_problem(key: str, value: str, credentials: bool) -> str | None:
    """
    Why the app would refuse this origin or proxy list at startup, which a deploy
    reaches only after it has migrated the database.
    """
    items = parse_app_list(value)
    if items is None:
        return (
            f'{key} starts with "[" and is not a JSON list of strings: write '
            '["a","b"] with double quotes, or a,b'
        )
    if key == PROXY_HOSTS_KEY:
        refused = [n for n, item in enumerate(items, 1) if not is_trustable_proxy(item)]
        if not refused:
            return None
        return (
            f"{key} entries number {refused} are no proxy: list IP addresses or CIDR "
            "ranges without a port, no wider than /8 (IPv4) or /32 (IPv6)"
        )
    any_site = {"*", "null"}
    refused = [
        n
        for n, item in enumerate(items, 1)
        if item not in any_site and not is_origin(item)
    ]
    if refused:
        return (
            f"{key} entries number {refused} are not origins as a browser sends them: "
            "scheme://host or scheme://host:port in lowercase, without a path, a "
            "trailing slash, a wildcard or the default port"
        )
    if credentials and any_site & set(items):
        return (
            f"{key} allows every site: list the front-end origins, or set "
            f"{CORS_CREDENTIALS_KEY}=false"
        )
    return None


def parse_queue_max(value: str) -> int | None:
    """Bytes in a pgBackRest size, or None when check_env does not accept it."""
    match = BACKUP_QUEUE_MAX_PATTERN.match(value)
    if match is None:
        return None
    number, unit = match.groups()
    size = int(number) * 1024 ** BACKUP_QUEUE_MAX_UNITS.get((unit or "").lower(), 0)
    low, high = BACKUP_QUEUE_MAX_RANGE
    return size if low <= size <= high else None


def is_dormant_s3_key(key: str, s3_enabled: bool) -> bool:
    """S3 keys other than the flag itself are optional while S3 is disabled."""
    return key.startswith(S3_KEY_PREFIX) and key != "S3_ENABLED" and not s3_enabled


def is_backup_enabled(env: dict[str, str]) -> bool:
    return as_bool(env.get(BACKUP_FLAG_KEY, "")) is True


def collect_backup_problems(
    example: dict[str, str], actual: dict[str, str] | None
) -> list[str]:
    """
    Checks raw .env.backup values (parse_raw_env) against .env.backup.example;
    `actual` is None when the file does not exist.
    """
    if actual is None:
        return [
            f"{BACKUP_ENV_FILE}: file not found next to .env, "
            f"{BACKUP_FLAG_KEY}=true needs it"
        ]

    problems = []
    missing_keys = sorted(set(example) - set(actual))
    if missing_keys:
        problems.append(f"{BACKUP_ENV_FILE}: missing keys: {', '.join(missing_keys)}")

    for key, raw in sorted(actual.items()):
        value = raw.strip()
        if any(character in value for character in BACKUP_FORBIDDEN_CHARACTERS):
            problems.append(
                f'{BACKUP_ENV_FILE}: {key} contains a quote, "$" or "#", '
                "which compose and docker read differently"
            )
            continue

        if key in BACKUP_FILE_REQUIRED_KEYS and not value:
            problems.append(f"{BACKUP_ENV_FILE}: {key} is empty")
            continue

        is_secret = bool(SECRET_KEY_PATTERN.search(key))
        if (is_secret and value == example.get(key)) or (
            PLACEHOLDER_MARKER in value.lower()
        ):
            problems.append(
                f"{BACKUP_ENV_FILE}: {key} still holds the placeholder value "
                f"from {BACKUP_ENV_EXAMPLE_FILE}"
            )
        elif key == BACKUP_ENDPOINT_KEY and "/" in value:
            # pgBackRest takes a bare host; a scheme or a path fails only at
            # stanza-create, after PostgreSQL already archives into the spool.
            problems.append(
                f"{BACKUP_ENV_FILE}: {key} must be a host without scheme or path "
                "(nbg1.your-objectstorage.com)"
            )
        elif key == BACKUP_CIPHER_PASS_KEY and not BACKUP_CIPHER_PASS_PATTERN.match(
            value
        ):
            problems.append(
                f"{BACKUP_ENV_FILE}: {key} must be at least 32 letters and digits "
                "(openssl rand -hex 32)"
            )

    return problems


def collect_problems(example: dict[str, str], actual: dict[str, str]) -> list[str]:
    problems = []

    s3_enabled = as_bool(actual.get("S3_ENABLED", "")) is True
    backup_enabled = is_backup_enabled(actual)

    missing_keys = sorted(
        key
        for key in set(example) - set(actual)
        if not is_dormant_s3_key(key, s3_enabled)
    )
    if missing_keys:
        problems.append(f"Missing keys in .env: {', '.join(missing_keys)}")

    # One of the two is always false, so neither can be forbidden on its own: both
    # false sends mail in the clear, both true is a handshake no server accepts.
    email_tls = [as_bool(actual.get(key, "")) for key in EMAIL_TLS_KEYS]
    if email_tls in ([True, True], [False, False]):
        problems.append(f"Exactly one of {' and '.join(EMAIL_TLS_KEYS)} must be true")

    sender = actual.get("EMAIL_FROM_ADDRESS") or actual.get("EMAIL_USER")
    if sender is not None and not EMAIL_ADDRESS_PATTERN.fullmatch(sender):
        problems.append(
            "EMAIL_FROM_ADDRESS, or EMAIL_USER when it is blank, must be an email "
            "address"
        )

    # The app refuses these at startup, which a deploy reaches only after it has
    # migrated the database.
    lifetimes = {
        key: as_positive_int(actual[key])
        for key in TOKEN_LIFETIME_KEYS
        if key in actual
    }
    problems.extend(
        f"{key} must be a positive whole number"
        for key, minutes in lifetimes.items()
        if minutes is None
    )
    access = lifetimes.get(ACCESS_LIFETIME_KEY)
    refresh = lifetimes.get(REFRESH_LIFETIME_KEY)
    if access is not None and refresh is not None and access > refresh:
        problems.append(f"{ACCESS_LIFETIME_KEY} must not exceed {REFRESH_LIFETIME_KEY}")

    if s3_enabled and as_bool(actual.get(S3_VERIFY_SSL_KEY, "")) is False:
        problems.append(
            f"{S3_VERIFY_SSL_KEY}=false is not allowed outside local development"
        )

    sentry_enabled = as_bool(actual.get("SENTRY_ENABLED", "")) is True
    if sentry_enabled and not actual.get("SENTRY_DSN", "").strip():
        problems.append("SENTRY_DSN is empty: SENTRY_ENABLED=true needs it set")

    for key, value in sorted(actual.items()):
        skip_s3_placeholder = is_dormant_s3_key(key, s3_enabled)
        is_secret = bool(SECRET_KEY_PATTERN.search(key))
        copied_from_example = is_secret and value and value == example.get(key)
        if not skip_s3_placeholder and (
            copied_from_example or PLACEHOLDER_MARKER in value.lower()
        ):
            problems.append(
                f"{key} still holds the placeholder value from .env.example"
            )

        forbidden = FORBIDDEN_BOOLEANS.get(key)
        if forbidden is not None and as_bool(value) is forbidden:
            problems.append(f"{key}={value} is not allowed outside local development")

        if key in TOKEN_NAME_KEYS and value.strip() == TEMPLATE_PROJECT_NAME:
            problems.append(
                f"{key} still names the template: run make init-project or set "
                "the project's own name"
            )

        if key in REQUIRED_IN_DEPLOY_KEYS and not value.strip():
            needed = (
                "the name of a profile in infra/resources"
                if key == RESOURCE_PROFILE_KEY
                else "it set"
            )
            problems.append(f"{key} is empty: a deploy needs {needed}")

        if key == REDIS_PASSWORD_KEY and REDIS_PASSWORD_FORBIDDEN.search(value):
            problems.append(
                f"{key} holds whitespace or one of \" ' ` \\ ; & | < > ( ), which compose "
                "changes in the command line of Redis: Redis would get another password "
                "than the app"
            )

        if key == BACKUP_FLAG_KEY and not value.strip():
            problems.append(f"{key} is empty: set true or false")
        elif key == BACKUP_FLAG_KEY and as_bool(value) is None:
            problems.append(f"{key}={value} is not a boolean")

        if key == BACKUP_QUEUE_MAX_KEY and backup_enabled and not value.strip():
            problems.append(f"{key} is empty: {BACKUP_FLAG_KEY}=true needs it set")
        elif (
            key == BACKUP_QUEUE_MAX_KEY
            and backup_enabled
            and (parse_queue_max(value) is None)
        ):
            problems.append(
                f"{key}={value} is not a size pgBackRest accepts: a whole number "
                "with an optional unit (MiB, GiB, TiB; MB, GB, TB read the same), "
                "between 16MiB (one WAL segment) and 4PiB"
            )

        if value and value == EXAMPLE_MAIL_VALUES.get(key):
            problems.append(f"{key} still holds the example value from .env.example")

        if key == CORS_ORIGINS_KEY and any(
            is_local_hostname(host.strip("[]"))
            # JSON may write the slashes of an origin as `\/`.
            for host in CORS_ORIGIN_HOST.findall(value.replace("\\/", "/"))
        ):
            problems.append(
                f"{key} names localhost: list the deployed front-end's origins only"
            )

        elif key in (CORS_ORIGINS_KEY, PROXY_HOSTS_KEY):
            list_problem = find_list_problem(
                key,
                value,
                credentials=as_bool(actual.get(CORS_CREDENTIALS_KEY, "")) is not False,
            )
            if list_problem is not None:
                problems.append(list_problem)

        if key in PUBLIC_URL_KEYS and points_at_localhost(value):
            problems.append(
                f"{key}={value} points at localhost: users receive email links "
                "they cannot open"
            )

    return problems


def check_env_file() -> None:
    """
    Checks that .env carries every key from .env.example and no placeholder values,
    and with BACKUP_ENABLED true does the same for .env.backup.
    """
    try:
        example = parse_env(ENV_EXAMPLE_FILE)
        actual = parse_env(ENV_FILE)
        backup_example = (
            parse_raw_env(BACKUP_ENV_EXAMPLE_FILE)
            if is_backup_enabled(actual)
            else None
        )
    except FileNotFoundError as e:
        print(f"File not found: {e}")
        raise SystemExit(1) from e

    problems = collect_quoting_problems(parse_raw_env(ENV_FILE))
    problems.extend(collect_problems(example, actual))
    if backup_example is not None:
        backup_actual = (
            parse_raw_env(BACKUP_ENV_FILE) if BACKUP_ENV_FILE.exists() else None
        )
        problems.extend(collect_backup_problems(backup_example, backup_actual))
    if problems:
        for problem in problems:
            print(problem)
        raise SystemExit(1)

    print("All required keys are present in .env.")


def print_env_value(key: str) -> None:
    """Prints one value of .env as compose reads it, empty when the key is absent,
    so shell callers (deploy.sh, the Makefile) need no dotenv parser of their own."""
    print(read_env_value(key))


def print_env_flag(key: str) -> None:
    """Prints `true` or `false` for a boolean in .env, parsed the way pydantic
    and the gate parse it, so a shell caller never compares spellings itself.
    Exits 1 on anything else, an absent key included."""
    value = read_env_value(key)
    parsed = as_bool(value)
    if parsed is None:
        print(f"{key}={value} is not a boolean", file=sys.stderr)
        raise SystemExit(1)
    print("true" if parsed else "false")


def read_env_value(key: str) -> str:
    try:
        entries = parse_env(ENV_FILE)
    except FileNotFoundError as e:
        print(f"File not found: {e}", file=sys.stderr)
        raise SystemExit(1) from e
    return entries.get(key, "")


def main(argv: list[str]) -> None:
    if not argv:
        check_env_file()
    elif len(argv) == 2 and argv[0] == "--get":
        print_env_value(argv[1])
    elif len(argv) == 2 and argv[0] == "--enabled":
        print_env_flag(argv[1])
    else:
        print("usage: check_env.py [--get KEY | --enabled KEY]", file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main(sys.argv[1:])
