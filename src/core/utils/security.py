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

# Every Argon2 call holds memory_cost (64 MB): the bounded executor caps that,
# where the default one allows min(32, cpu + 4) at once.
_password_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="argon2")

# Login verifies against it when the user does not exist, so the timing matches
# a real check: a real hash with the current parameters.
DUMMY_PASSWORD_HASH: str = password_hasher.hash("dummy-password")


async def hash_password(password: str) -> str:
    return await asyncio.get_running_loop().run_in_executor(
        _password_executor, password_hasher.hash, password
    )


def is_password_hash(value: str) -> bool:
    try:
        extract_parameters(value)
    except InvalidHashError:
        return False
    return True


def needs_password_rehash(hashed_password: str) -> bool:
    return password_hasher.check_needs_rehash(hashed_password)


async def verify_password(plain_password: str, hashed_password: str) -> bool:
    """False means one thing: the password is wrong. Any other hasher failure raises."""
    try:
        return await asyncio.get_running_loop().run_in_executor(
            _password_executor, password_hasher.verify, hashed_password, plain_password
        )
    except VerifyMismatchError:
        return False


async def password_still_matches(
    plain_password: str, verified_hash: str, stored_hash: str
) -> bool:
    """Whether a password verified against `verified_hash` also matches the hash the row
    holds now, read under its lock.

    A different hash is verified, not refused: a concurrent sign-in may have
    rehashed the same password.
    """
    if stored_hash == verified_hash:
        return True
    return await verify_password(plain_password, stored_hash)


def generate_otp(length: int = 5) -> str:
    """Digits only, so the throttle in front of an OTP flow makes it safe, not its
    entropy."""
    if length <= 0:
        raise ValueError(f"OTP length must be greater than 0, given {length}.")

    return "".join(secrets.choice("0123456789") for _ in range(length))


def mask_email(email: str | EmailStr) -> str:
    """Mask an address down to `ab***@cd***` for logs and Sentry.

    Never raises: a malformed address must not replace the record it annotates.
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
    """A Redis key that carries an identifier (an email, a phone, a login) hashed: a raw
    one would show up in SCAN, MONITOR and RDB dumps.

    The caller normalizes it first: folding case here would merge two principals of
    a realm whose logins are case-sensitive.
    """
    digest = hashlib.sha256(identifier.encode("utf-8")).hexdigest()
    return f"{prefix}:{digest}"


def normalize_email(email: str) -> str:
    """The one canonical form stored, compared and hashed into throttle keys."""
    return email.strip().lower()
