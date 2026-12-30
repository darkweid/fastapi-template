from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.utils.datetime_utils import get_utc_now
from src.user.models import User
from tests.factories.user_factory import build_user

pytestmark = pytest.mark.asyncio(loop_scope="session")


def _user(username: str) -> User:
    return build_user(email=f"{uuid4().hex}@example.com", username=username)


async def test_a_username_is_taken_in_any_case(db_session: AsyncSession) -> None:
    """`Boss.Name` and `boss.name` read as one person, so a second account under
    the other spelling can pass for the first."""
    marker = uuid4().hex
    first = _user(f"Boss.{marker}")
    db_session.add(first)
    await db_session.flush()
    await db_session.refresh(first)
    assert first.username == f"Boss.{marker}"

    db_session.add(_user(f"boss.{marker}"))
    with pytest.raises(IntegrityError, match="uq_users_username_not_deleted"):
        await db_session.flush()


async def test_a_deleted_account_frees_its_username(db_session: AsyncSession) -> None:
    marker = uuid4().hex
    gone = _user(f"Boss.{marker}")
    gone.is_deleted, gone.deleted_at = True, get_utc_now()
    db_session.add_all([gone, _user(f"boss.{marker}")])

    await db_session.flush()
