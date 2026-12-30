from typing import NotRequired, TypedDict


class JWTPayload(TypedDict):
    sub: str
    exp: int
    iat: int
    iss: str
    # A product signs one audience; a shared identity service may name several.
    aud: str | list[str]
    # Not a Literal: a realm names its own single-use modes.
    mode: str
    jti: NotRequired[str]
    session_id: NotRequired[str]
