from enum import StrEnum
from typing import Annotated

from fastapi import Header


class TokenTransport(StrEnum):
    """
    How the refresh token is delivered to the client.

    This decides the shape of the response only, and a refresh authenticated by the
    cookie answers with the cookie whatever the client declares. It never decides
    how an incoming refresh token is read: a client must not be able to opt out of
    the CSRF check by declaring a transport.
    """

    COOKIE = "cookie"
    BODY = "body"


async def get_token_transport(
    x_token_transport: Annotated[TokenTransport | None, Header()] = None,
) -> TokenTransport:
    """A native client that forgets the header fails at integration time; the reverse
    default would silently downgrade browser security."""
    return x_token_transport or TokenTransport.COOKIE
