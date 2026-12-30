from collections.abc import Sequence
from datetime import date, datetime
from math import ceil
import re
from typing import Annotated, Any, Generic, TypeVar

from pydantic import BeforeValidator, Field, field_validator

from src.core.database.filters import FilterCondition
from src.core.database.query import ListQuery, SortOrder
from src.core.schemas import Base, NulFreeStr

T = TypeVar("T")
SchemaT = TypeVar("SchemaT", bound=Base)

# `(page - 1) * size` is bound as OFFSET, a bigint: a huge page would overflow
# it and answer 500.
MAX_PAGE = 100_000

_BARE_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _parse_bare_date(value: object) -> object:
    """Settle `YYYY-MM-DD` as a date before the union sees it: pydantic's reading would
    depend on the order of the union's members."""
    if isinstance(value, str) and _BARE_DATE.fullmatch(value):
        return date.fromisoformat(value)
    return value


DateBound = Annotated[datetime | date, BeforeValidator(_parse_bare_date)]


class PaginationParams(Base):
    page: int = Field(default=1, ge=1, le=MAX_PAGE)
    size: int = Field(default=50, ge=1, le=100)


class SortableListQueryParams(PaginationParams):
    """Query parameters for a list endpoint with no searchable columns, where the
    `search` of `ListQueryParams` could only answer 400.

    A bare `date_to` includes that whole day; a bare date or a datetime without an
    offset is read in `ListQuery.local_timezone`.
    """

    # A column name the repository allowlists; none is longer.
    order_by: str | None = Field(default=None, max_length=64)
    order: SortOrder = "desc"
    date_from: DateBound | None = None
    date_to: DateBound | None = None

    @field_validator("order_by", "search", mode="after", check_fields=False)
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        """Blank reads as not sent: a client that submits its whole filter form sends
        `search=` and `order_by=`, and an empty `order_by` would answer 400.

        `check_fields=False` because `search` only exists on the subclass.
        """
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @property
    def search_term(self) -> str | None:
        """What reaches `ListQuery.search`. `ListQueryParams` overrides it."""
        return None

    def to_list_query(
        self,
        conditions: FilterCondition | None = None,
        date_field: str = "created_at",
    ) -> ListQuery:
        return ListQuery(
            search=self.search_term,
            date_from=self.date_from,
            date_to=self.date_to,
            date_field=date_field,
            order_by=self.order_by,
            order=self.order,
            conditions=conditions,
        )


class ListQueryParams(SortableListQueryParams):
    """`SortableListQueryParams` plus the free-text search of `ListQuery`."""

    search: NulFreeStr | None = Field(default=None, max_length=100)

    @property
    def search_term(self) -> str | None:
        return self.search


class PaginatedResponse(Base, Generic[T]):
    items: list[T]
    total: int
    page: int
    size: int
    pages: int


def make_paginated_response(
    *,
    items: Sequence[Any],
    total: int,
    pagination: PaginationParams,
    schema: type[SchemaT] | None = None,
) -> PaginatedResponse[Any]:
    pages = ceil(total / pagination.size) if total else 0
    if schema is not None:
        parsed_items = [
            item if isinstance(item, schema) else schema.model_validate(item)
            for item in items
        ]
    else:
        parsed_items = list(items)
    return PaginatedResponse(
        items=parsed_items,
        total=total,
        page=pagination.page,
        size=pagination.size,
        pages=pages,
    )
