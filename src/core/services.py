from collections.abc import Sequence
from typing import Any, Generic, TypeVar, cast

from sqlalchemy import ColumnElement
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.database.base import Base as SQLAlchemyBase
from src.core.database.query import ListQuery
from src.core.database.repositories import BaseRepository
from src.core.database.types import EagerLoadSequence
from src.core.errors.exceptions import InstanceNotFoundException
from src.core.pagination import (
    PaginatedResponse,
    PaginationParams,
    make_paginated_response,
)
from src.core.schemas import Base as PydanticBase

ModelType = TypeVar("ModelType", bound=SQLAlchemyBase)
RepositoryType = TypeVar("RepositoryType", bound=BaseRepository[Any])
ResponseSchema = TypeVar("ResponseSchema", bound=PydanticBase)


class BaseService(Generic[ModelType, RepositoryType, ResponseSchema]):
    """
    The reads of one repository, for endpoints that need no use case.

    It writes nothing: a write goes through a use case and its unit of work, where
    the lock, the ownership check and the event log are.
    """

    # What `get_single_or_404` answers, "<model name> not found." when None.
    not_found_message: str | None = None

    def __init__(
        self,
        repository: RepositoryType,
        session: AsyncSession,
        response_schema: type[ResponseSchema] | None = None,
    ):
        self.repository = repository
        self.session = session
        self._response_schema = response_schema

    async def get_single(
        self,
        eager: EagerLoadSequence | None = None,
        **filters: Any,
    ) -> ModelType | None:
        """Retrieve a single record matching the filters."""
        return await self.repository.get_single(
            session=self.session, eager=eager, **filters
        )

    async def get_single_or_404(
        self, eager: EagerLoadSequence | None = None, **filters: Any
    ) -> ModelType:
        """Retrieve a single record matching the filters or raise a 404 error."""
        obj = await self.repository.get_single(
            session=self.session, eager=eager, **filters
        )
        if obj is None:
            raise InstanceNotFoundException(
                self.not_found_message or f"{self.repository.model.__name__} not found."
            )
        return cast(ModelType, obj)

    async def get_list(
        self,
        eager: EagerLoadSequence | None = None,
        where: Sequence[ColumnElement[bool]] = (),
        **filters: Any,
    ) -> list[ModelType]:
        """Retrieve a list of records matching the filters."""
        return await self.repository.get_list(
            session=self.session, eager=eager, where=where, **filters
        )

    async def get_paginated_list(
        self,
        pagination: PaginationParams,
        eager: EagerLoadSequence | None = None,
        query: ListQuery | None = None,
        where: Sequence[ColumnElement[bool]] = (),
        **filters: Any,
    ) -> PaginatedResponse[ResponseSchema]:
        """Retrieve a paginated list of records matching the filters."""
        items, total = await self.repository.get_paginated_list(
            session=self.session,
            page=pagination.page,
            size=pagination.size,
            eager=eager,
            query=query,
            where=where,
            **filters,
        )
        schema_to_use: type[ResponseSchema] | None = self._response_schema
        if schema_to_use is None:
            raise ValueError("response_schema must be provided for paginated responses")

        return make_paginated_response(
            items=items,
            total=total,
            pagination=pagination,
            schema=schema_to_use,
        )
