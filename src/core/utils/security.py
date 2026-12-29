import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import secrets

from argon2 import PasswordHasher, extract_parameters
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from pydantic import EmailStr

from loggers import get_logger

logger = get_logger(__name__)

password_hasher = PasswordHasher(
    memory_cost=65536,  # 64 MB
    time_cost=3,
    parallelism=2,
)

# Every concurrent Argon2 call holds memory_cost (64 MB) for its duration.
# A dedicated bounded executor caps hashing memory at max_workers * 64 MB
# no matter how many requests arrive at once; the default executor would
# allow up to min(32, cpu + 4) simultaneous hashes.
_password_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="argon2")

# Computed once at import. Login verifies against it when the user does not
# exist, so failure timing matches a real password check; it must be a real
# hash produced with the current parameters.
DUMMY_PASSWORD_HASH: str = password_hasher.hash("dummy-password")


async def hash_password(password: str) -> str:
    """Hash a plaintext password with Argon2 off the event loop."""
    return await asyncio.get_running_loop().run_in_executor(
        _password_executor, password_hasher.hash, password
    )


def is_password_hash(value: str) -> bool:
    """Check whether the given value is a structurally valid Argon2 hash."""
    try:
        extract_parameters(value)
    except InvalidHashError:
        return False
    return True


def needs_password_rehash(hashed_password: str) -> bool:
    """True when the hash was made with outdated parameters."""
    return password_hasher.check_needs_rehash(hashed_password)


async def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a password against its hash off the event loop.

    False means one thing: the password is wrong. Any other hasher failure (no
    memory for it, a corrupt hash) raises.
    """
    try:
        return await asyncio.get_running_loop().run_in_executor(
            _password_executor, password_hasher.verify, hashed_password, plain_password
        )
    except VerifyMismatchError:
        return False


async def password_still_matches(
    plain_password: str, verified_hash: str, stored_hash: str
) -> bool:
    """
    Whether a password verified against `verified_hash` also matches the hash
    the row holds now, read under its lock.

    Equal hashes cost nothing. A different one is verified rather than refused:
    a concurrent sign-in may have rehashed the same password.
    """
    if stored_hash == verified_hash:
        return True
    return await verify_password(plain_password, stored_hash)


def generate_otp(length: int = 5) -> str:
    """Digits only, drawn from `secrets` - short enough to retype, so the
    throttle in front of every OTP flow is what makes it safe, not its entropy."""
    if length <= 0:
        raise ValueError(f"OTP length must be greater than 0, given {length}.")

    return "".join(secrets.choice("0123456789") for _ in range(length))


def mask_email(email: str | EmailStr) -> str:
    """Mask an address down to `ab***@cd***` for logs and Sentry.

    Never raises. It runs on logging and error paths, where a malformed address
    must not replace the record it was meant to annotate; anything unparseable
    masks to `***`.
    """
    try:
        email_str = str(email)
        local, domain = email_str.split("@", 1)
        masked_local = (local[:2] + "***") if local else "*****"
        masked_domain = (domain[:2] + "***") if domain else "*****"
        return f"{masked_local}@{masked_domain}"
    except Exception:
        return "***"


def build_throttle_key(prefix: str, identifier: str) -> str:
    """
    Build a Redis key that carries a caller identifier without storing it raw.

    The identifier may be an email, a phone number or a login: all of them are
    personal data that would otherwise show up in SCAN, MONITOR and RDB dumps.

    It is hashed exactly as supplied. Case folding here would be a realm's
    decision made in the wrong place: for a realm whose logins are
    case-sensitive it would collapse two distinct principals onto one throttle
    counter and one challenge slot. Callers normalize first - the user realm
    does it through EmailNormalizationMixin.
    """
    digest = hashlib.sha256(identifier.encode("utf-8")).hexdigest()
    return f"{prefix}:{digest}"


def normalize_email(email: str) -> str:
    """Strip surrounding whitespace and case-fold - the one canonical form
    stored, compared and hashed into throttle keys."""
    return email.strip().lower()
