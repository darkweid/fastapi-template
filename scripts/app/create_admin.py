"""Bootstrap the first admin account.

Run once against a fresh deployment: `make create-admin`. Reads ADMIN_EMAIL
and ADMIN_PASSWORD from the environment (both required); ADMIN_FIRST_NAME,
ADMIN_LAST_NAME, ADMIN_USERNAME and ADMIN_PHONE are optional, defaulting to
values meant to be edited afterwards through the application itself.
"""

import asyncio
from contextlib import AsyncExitStack
from functools import partial
import os
import sys

from pydantic import EmailStr, ValidationError
from redis.asyncio import Redis
from sqlalchemy.exc import IntegrityError

from loggers import get_logger
from src.core.auth.challenges import ActiveChallengeRegistry
from src.core.auth.token_helpers import invalidate_all_sessions
from src.core.cache.interface import Cache
from src.core.cache.lifecycle import (
    on_cache_shutdown,
    on_cache_startup,
    open_cache_redis_client,
)
from src.core.cache.runtime import get_cache_instance
from src.core.database.session import tasks_async_session
from src.core.database.uow import ApplicationUnitOfWork
from src.core.redis.core import create_redis_client
from src.core.schemas import (
    Base,
    EmailNormalizationMixin,
    StrongPasswordValidationMixin,
)
from src.core.utils.security import hash_password, mask_email
from src.event_log.actor import Actor
from src.main.config import config
from src.user.auth.realm import (
    RESET_PASSWORD_PURPOSE,
    USER_AUTH_REALM,
    VERIFICATION_PURPOSE,
)
from src.user.auth.schemas import CreateUserModel
from src.user.cache_keys import user_cache_keys
from src.user.enums import UserRole
from src.user.events import UserPasswordReset, UserRoleGranted

logger = get_logger(__name__)

DEFAULT_FIRST_NAME = "Admin"
DEFAULT_LAST_NAME = "User"
DEFAULT_PHONE_NUMBER = "+10000000000"

USAGE = (
    "Usage: ADMIN_EMAIL=<email> ADMIN_PASSWORD=<password> "
    "python -m scripts.app.create_admin"
)


class _AdminCredentialsModel(
    StrongPasswordValidationMixin, EmailNormalizationMixin, Base
):
    """Validates the admin email/password with the same rules as self-registration.

    An email that fails EmailStr validation would create an account nobody
    could ever log into (login validates the same way), so it is rejected
    here rather than left to surface later as an unexplained login failure.
    """

    email: EmailStr
    password: str


async def ensure_admin(
    uow: ApplicationUnitOfWork,
    redis_client: Redis,
    cache: Cache,
    *,
    email: str,
    password: str,
    first_name: str,
    last_name: str,
    username: str,
    phone_number: str,
) -> None:
    """
    Create the first admin account, or promote an existing one.

    An account that is already an admin is left alone, so running again never
    resets a password. Any other account with this email gets `password` and
    loses its sessions and mailed links: whoever registered the address first,
    even with a click on the verification mail, is not proved to be the operator.
    The profile arguments apply to a new account only, and are validated for one
    only, with the rules of self-registration.

    Email and password are validated with those rules before any repository call:
    an address that login would reject must not become an account nobody can sign
    into.
    """
    credentials = _AdminCredentialsModel(email=email, password=password)
    normalized_email = credentials.email
    masked_email = mask_email(normalized_email)

    # Hashed even when nothing will be written: this keeps Argon2 out of the
    # transaction.
    password_hash = await hash_password(password)
    async with uow:
        # Locked: a second run waits here and finds the admin the first one made,
        # and a sign-in holding the row has its session in Redis before the wipe.
        existing_user = await uow.users.get_single(
            uow.session, for_update=True, populate_existing=True, email=normalized_email
        )
        if existing_user and existing_user.role == UserRole.ADMIN:
            logger.warning(
                "[Create Admin] %s is already an admin: nothing changed, "
                "ADMIN_PASSWORD was not applied.",
                masked_email,
            )
            return

        if existing_user:
            await uow.users.update(
                uow.session,
                {
                    "role": UserRole.ADMIN,
                    "password_hash": password_hash,
                    "is_active": True,
                    "is_verified": True,
                },
                id=existing_user.id,
            )
            await uow.flush()
            await invalidate_all_sessions(
                str(existing_user.id), redis_client, keys=USER_AUTH_REALM.keys
            )
            await redis_client.delete(
                USER_AUTH_REALM.keys.login_failures(normalized_email)
            )
            challenges = ActiveChallengeRegistry(USER_AUTH_REALM)
            for purpose in (VERIFICATION_PURPOSE, RESET_PASSWORD_PURPOSE):
                await challenges.invalidate(purpose, normalized_email, redis_client)
                await redis_client.delete(
                    USER_AUTH_REALM.keys.link_sends(purpose, normalized_email)
                )
            namespace = user_cache_keys.namespace(existing_user.id)
            await cache.invalidate(namespace)
            uow.add_after_commit_hook(partial(cache.invalidate, namespace))
            await uow.publish(
                Actor.system(), UserPasswordReset(object_id=existing_user.id)
            )
            await uow.publish(
                Actor.system(),
                UserRoleGranted(object_id=existing_user.id, role=UserRole.ADMIN),
            )
            await uow.commit()
            logger.info(
                "[Create Admin] %s already existed: promoted to admin with "
                "ADMIN_PASSWORD, its sessions and mailed links ended.",
                masked_email,
            )
            return

        profile = CreateUserModel(
            first_name=first_name,
            last_name=last_name,
            email=normalized_email,
            username=username,
            phone_number=phone_number,
            password=password,
        )
        user = await uow.users.create(
            uow.session,
            {
                **profile.model_dump(exclude={"password"}),
                "password_hash": password_hash,
                "role": UserRole.ADMIN,
                "is_active": True,
                "is_verified": True,
            },
        )
        await uow.flush()
        await uow.publish(
            Actor.system(), UserRoleGranted(object_id=user.id, role=UserRole.ADMIN)
        )
        await uow.commit()
        logger.info("[Create Admin] %s created as admin.", masked_email)


async def main() -> None:
    email = os.environ.get("ADMIN_EMAIL", "")
    password = os.environ.get("ADMIN_PASSWORD", "")
    if not email or not password:
        print(USAGE, file=sys.stderr)
        raise SystemExit(2)

    local_part = email.split("@", 1)[0]
    first_name = os.environ.get("ADMIN_FIRST_NAME") or DEFAULT_FIRST_NAME
    last_name = os.environ.get("ADMIN_LAST_NAME") or DEFAULT_LAST_NAME
    username = os.environ.get("ADMIN_USERNAME") or local_part
    phone_number = os.environ.get("ADMIN_PHONE") or DEFAULT_PHONE_NUMBER

    async with AsyncExitStack() as stack, tasks_async_session() as session:
        redis_client = create_redis_client(config.redis.dsn)
        stack.push_async_callback(redis_client.aclose)
        stack.push_async_callback(on_cache_shutdown)
        await on_cache_startup(await open_cache_redis_client(stack, redis_client))
        uow: ApplicationUnitOfWork = ApplicationUnitOfWork(session)
        try:
            await ensure_admin(
                uow,
                redis_client,
                get_cache_instance(),
                email=email,
                password=password,
                first_name=first_name,
                last_name=last_name,
                username=username,
                phone_number=phone_number,
            )
        except ValidationError as exc:
            # Only ['msg'] is ever printed - pydantic also carries the raw
            # input under ['input'] (and in str(exc)), which would echo the
            # password back on a validation failure.
            for error in exc.errors():
                field = str(error["loc"][0]).upper() if error["loc"] else "INPUT"
                # `phone_number` is read from ADMIN_PHONE.
                field = field.removesuffix("_NUMBER")
                print(f"Invalid ADMIN_{field}: {error['msg']}", file=sys.stderr)
            raise SystemExit(2) from exc
        except IntegrityError:
            # The driver's text quotes the row, so it is neither printed nor chained.
            print(
                "ADMIN_USERNAME or ADMIN_EMAIL is already taken; nothing was "
                "created. Set another ADMIN_USERNAME, or run again if the address "
                "was registered a moment ago.",
                file=sys.stderr,
            )
            raise SystemExit(1) from None


if __name__ == "__main__":
    asyncio.run(main())
