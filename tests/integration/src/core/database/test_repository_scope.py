"""Repository rules that need tables the application does not have: a tenant scope,
a collection loaded by a join, a foreign key that refuses a delete.

The tables live in the transaction of each test and go away with it.
"""

from collections.abc import AsyncGenerator
import json
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import ForeignKey, String, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.core.database.base import Base
from src.core.database.filters import FilterCondition
from src.core.database.mixins import IntegerIDMixin, SoftDeleteMixin
from src.core.database.repositories import BaseRepository, SoftDeleteRepository
from src.core.middleware import handle_postgresql_error

pytestmark = pytest.mark.asyncio(loop_scope="session")


class Project(Base, IntegerIDMixin, SoftDeleteMixin):
    __tablename__ = "scope_projects"

    tenant: Mapped[str] = mapped_column(String(10))
    members: Mapped[list[Member]] = relationship(lazy="joined", passive_deletes="all")


class Member(Base, IntegerIDMixin):
    __tablename__ = "scope_members"

    name: Mapped[str] = mapped_column(String(10))
    project_id: Mapped[int] = mapped_column(ForeignKey("scope_projects.id"))


class Invoice(Base, IntegerIDMixin):
    __tablename__ = "scope_invoices"

    project_id: Mapped[int] = mapped_column(
        ForeignKey("scope_projects.id", ondelete="RESTRICT")
    )


class ProjectRepository(SoftDeleteRepository[Project]):
    model = Project


class TenantProjectRepository(ProjectRepository):
    def _scope_filters(self, filters: dict[str, Any]) -> dict[str, Any]:
        return {"tenant": "own", **super()._scope_filters(filters)}


class HardDeleteProjectRepository(BaseRepository[Project]):
    model = Project


class MemberRepository(BaseRepository[Member]):
    model = Member


@pytest_asyncio.fixture(loop_scope="session")
async def session(db_session: AsyncSession) -> AsyncGenerator[AsyncSession]:
    tables = [model.__table__ for model in (Project, Member, Invoice)]
    connection = await db_session.connection()
    await connection.run_sync(Base.metadata.create_all, tables=tables)
    db_session.add_all(
        [
            Project(tenant="own", members=[Member(name="Ada"), Member(name="Bob")]),
            Project(tenant="own", members=[Member(name="Bob")]),
            Project(tenant="own", is_deleted=True),
            Project(tenant="foreign"),
        ]
    )
    await db_session.flush()
    db_session.expunge_all()
    yield db_session
    await db_session.rollback()


async def test_a_batch_delete_stays_inside_the_scope(session: AsyncSession) -> None:
    deleted = await TenantProjectRepository().batch_soft_delete(
        session, FilterCondition(gte={"id": 0})
    )

    assert deleted == 2
    assert await ProjectRepository().count(session) == 1
    assert await ProjectRepository().count(session, tenant="foreign") == 1


async def test_count_and_a_strict_exists_see_only_matching_rows(
    session: AsyncSession,
) -> None:
    projects = ProjectRepository()

    assert await projects.count(session, tenant="own") == 2
    assert await projects.exists(session, strict_single=True, tenant="foreign")
    assert not await projects.exists(session, strict_single=True, tenant="own")
    assert not await projects.exists(session, strict_single=True, tenant="missing")
    assert not await projects.exists(session, tenant="missing")


async def test_a_list_filters_by_a_subquery(session: AsyncSession) -> None:
    where = [
        Project.id.in_(select(Member.project_id).where(Member.name == "Bob")),
        Project.tenant == "own",
    ]

    listed = await ProjectRepository().get_list(session, where=where)
    page, total = await ProjectRepository().get_paginated_list(
        session, page=1, size=1, where=where
    )

    assert len(listed) == 2
    assert (len(page), total) == (1, 2)


async def test_writes_accept_a_collection_loaded_by_a_join(
    session: AsyncSession,
) -> None:
    project_id = await session.scalar(
        select(Member.project_id).group_by(Member.project_id).having(func.count() == 2)
    )

    updated = await ProjectRepository().update(
        session, {"tenant": "new"}, id=project_id
    )
    assert updated is not None
    assert len(updated.members) == 2
    assert await ProjectRepository().delete(session, id=project_id) is updated


@pytest.mark.parametrize("child", [Member, Invoice], ids=["no-action", "restrict"])
async def test_deleting_a_parent_still_in_use_is_a_conflict(
    session: AsyncSession, child: type[Member | Invoice]
) -> None:
    parent = await session.scalar(
        select(Project.id).where(
            Project.tenant == ("own" if child is Member else "foreign"),
            Project.is_deleted.is_(False),
        )
    )
    if child is Invoice:
        session.add(Invoice(project_id=parent))
    await HardDeleteProjectRepository().delete(session, id=parent)

    with pytest.raises(IntegrityError) as caught:
        await session.flush()

    handled = handle_postgresql_error(caught.value)
    assert handled.response.status_code == 409
    assert json.loads(handled.response.body) == {
        "code": "in_use",
        "message": "Resource is still in use.",
    }
    assert not handled.send_to_sentry


async def test_a_missing_parent_is_a_bad_reference(session: AsyncSession) -> None:
    await MemberRepository().create(session, {"name": "Eve", "project_id": 0})

    with pytest.raises(IntegrityError) as caught:
        await session.flush()

    handled = handle_postgresql_error(caught.value)
    assert handled.response.status_code == 400
    assert json.loads(handled.response.body)["code"] == "invalid_reference"
