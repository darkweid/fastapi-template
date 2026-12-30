import inspect
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from src.core.database.base import Base as SQLAlchemyBase
from src.core.database.query import ListQuery
from src.core.database.repositories import BaseRepository
from src.core.errors.exceptions import InstanceNotFoundException
from src.core.pagination import PaginationParams
from src.core.schemas import Base as PydanticBase
from src.core.services import BaseService


class ServiceModel(SQLAlchemyBase):
    __tablename__ = "service_listing_models"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64))


class ServiceModelView(PydanticBase):
    id: int
    name: str


class ServiceModelRepository(BaseRepository[ServiceModel]):
    model = ServiceModel
    searchable_fields = ("name",)
    sortable_fields = ("name",)


@pytest.mark.asyncio
async def test_base_service_passes_list_query_to_repository() -> None:
    repository = ServiceModelRepository()
    repository.get_paginated_list = AsyncMock(return_value=([], 0))
    service: BaseService[ServiceModel, ServiceModelRepository, ServiceModelView] = (
        BaseService(
            repository=repository, session=AsyncMock(), response_schema=ServiceModelView
        )
    )
    where = [ServiceModel.name != "beta"]
    list_query = ListQuery(search="alpha", order_by="name", order="asc")

    response = await service.get_paginated_list(
        pagination=PaginationParams(page=1, size=10),
        query=list_query,
        where=where,
        is_active=True,
    )

    assert response.total == 0
    assert repository.get_paginated_list.await_args.kwargs["query"] is list_query
    assert repository.get_paginated_list.await_args.kwargs["where"] is where
    assert repository.get_paginated_list.await_args.kwargs["is_active"] is True
    assert "query" in inspect.signature(BaseService.get_paginated_list).parameters


async def test_base_service_passes_conditions_to_an_unpaged_list() -> None:
    """A dropped condition returns rows the caller must not see."""
    repository = ServiceModelRepository()
    repository.get_list = AsyncMock(return_value=[])
    service: BaseService[ServiceModel, ServiceModelRepository, ServiceModelView] = (
        BaseService(repository=repository, session=AsyncMock())
    )
    where = [ServiceModel.name != "beta"]

    await service.get_list(where=where, is_active=True)

    assert repository.get_list.await_args.kwargs["where"] is where
    assert repository.get_list.await_args.kwargs["is_active"] is True


class NamedService(BaseService[ServiceModel, ServiceModelRepository, ServiceModelView]):
    not_found_message = "Listing not found."


@pytest.mark.parametrize(
    ("service_class", "message"),
    [(BaseService, "ServiceModel not found."), (NamedService, "Listing not found.")],
)
async def test_a_missing_record_is_named_by_the_service(
    service_class: type[BaseService], message: str
) -> None:
    """A service whose use cases raise their own text must answer the same one."""
    repository = ServiceModelRepository()
    repository.get_single = AsyncMock(return_value=None)

    with pytest.raises(InstanceNotFoundException) as caught:
        await service_class(repository, AsyncMock()).get_single_or_404(id=1)

    assert caught.value.message == message
