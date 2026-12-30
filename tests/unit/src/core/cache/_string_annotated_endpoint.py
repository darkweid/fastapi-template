from __future__ import annotations

from fastapi import Request, Response

from src.core.schemas import Base


class StringAnnotatedSummary(Base):
    name: str


# Forward-reference strings, as `from __future__ import annotations` makes them
# in a fork's module. The --py314-plus pyupgrade hook skips this file for that
# reason.
async def read_user(
    user_id: str, request: Request, response: Response
) -> StringAnnotatedSummary:
    return StringAnnotatedSummary(name=f"user-{user_id}")
