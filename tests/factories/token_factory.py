from datetime import timedelta
from typing import Any
from uuid import uuid4

import jwt

from src.core.auth.jwt_payload_schema import JWTPayload
from src.core.auth.one_time_tokens import issue_one_time_token
from src.core.auth.tokens import create_access_token, create_refresh_token
from src.core.utils.datetime_utils import get_utc_now
from src.core.utils.security import normalize_email
from src.main.config import config
from src.user.auth.realm import (
    RESET_PASSWORD_PURPOSE,
    USER_AUTH_REALM,
    VERIFICATION_PURPOSE,
)


def build_access_payload(
    user_id: str,
    *,
    session_id: str | None = None,
    jti: str | None = None,
    expires_in_minutes: int | None = None,
) -> JWTPayload:
    expire = get_utc_now() + timedelta(
        minutes=expires_in_minutes or config.jwt.ACCESS_TOKEN_EXPIRE_MINUTES
    )
    return {
        "sub": user_id,
        "iat": int(get_utc_now().timestamp()),
        "exp": int(expire.timestamp()),
        "iss": config.jwt.JWT_ISSUER,
        "aud": config.jwt.JWT_AUDIENCE,
        "mode": "access_token",
        "jti": jti or str(uuid4()),
        "session_id": session_id or str(uuid4()),
    }


def build_refresh_payload(
    user_id: str,
    *,
    session_id: str | None = None,
    jti: str | None = None,
    expires_in_minutes: int | None = None,
) -> JWTPayload:
    expire = get_utc_now() + timedelta(
        minutes=expires_in_minutes or config.jwt.REFRESH_TOKEN_EXPIRE_MINUTES
    )
    return {
        "sub": user_id,
        "iat": int(get_utc_now().timestamp()),
        "exp": int(expire.timestamp()),
        "iss": config.jwt.JWT_ISSUER,
        "aud": config.jwt.JWT_AUDIENCE,
        "mode": "refresh_token",
        "jti": jti or str(uuid4()),
        "session_id": session_id or str(uuid4()),
    }


def encode_access_payload(payload: JWTPayload) -> str:
    return jwt.encode(payload, config.jwt.JWT_USER_SECRET_KEY, config.jwt.ALGORITHM)


async def build_access_token(
    data: dict[str, Any],
    redis_client: Any,
    *,
    session_id: str | None = None,
) -> str:
    return await create_access_token(
        data["sub"],
        redis_client,
        session_id=session_id or str(uuid4()),
        realm=USER_AUTH_REALM,
    )


async def build_refresh_token(
    data: dict[str, Any],
    redis_client: Any,
    *,
    session_id: str | None = None,
) -> str:
    return await create_refresh_token(
        data["sub"],
        redis_client,
        session_id=session_id or str(uuid4()),
        realm=USER_AUTH_REALM,
    )


async def build_verification_token(data: dict[str, Any], redis_client: Any) -> str:
    issued = await issue_one_time_token(
        realm=USER_AUTH_REALM,
        purpose=VERIFICATION_PURPOSE,
        identifier=normalize_email(str(data["email"])),
        mode="verification_token",
        ttl_minutes=config.jwt.VERIFICATION_TOKEN_EXPIRE_MINUTES,
        redis_client=redis_client,
    )
    return issued.token


async def build_reset_password_token(data: dict[str, Any], redis_client: Any) -> str:
    issued = await issue_one_time_token(
        realm=USER_AUTH_REALM,
        purpose=RESET_PASSWORD_PURPOSE,
        identifier=normalize_email(str(data["email"])),
        mode="reset_password_token",
        ttl_minutes=config.jwt.RESET_PASSWORD_TOKEN_EXPIRE_MINUTES,
        redis_client=redis_client,
    )
    return issued.token
