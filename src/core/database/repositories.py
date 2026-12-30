from collections.abc import Sequence
from dataclasses import replace
from typing import Any, Generic, TypeVar, cast

from sqlalchemy import (
    Enum as SAEnum,
    Select,
    String,
    Table,
    func,
    inspect as sqlalchemy_inspect,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.expression import ColumnClause

from loggers import get_logger
from src.core.database.base import Base as SQLAlchemyBase
from src.core.database.filters import FilterCondition
from src.core.database.mixins import SoftDeleteMixin
from src.core.database.query import ListQuery, RelatedSearch, SortOrder
from src.core.database.transactions import advisory_xact_lock, try_advisory_xact_lock
from src.core.database.types import EagerLoadSequence
from src.core.errors.describe import describe_error
from src.core.utils.datetime_utils import get_utc_now

logger = get_logger(__name__)

T = TypeVar("T", bound=SQLAlchemyBase)
ANY_STATE = object()


class BaseRepository(Generic[T]):
    model: type[T]

    # Columns a client may search and sort by. Empty by default: both names come
    # from client input, so a domain opts in.
    searchable_fields: tuple[str, ...] = ()
    sortable_fields: tuple[str, ...] = ()
    default_order_by: str | None = None
    # Sort fields under which the primary key tiebreaker stays ascending
    # (`ListQuery.build_order_by`).
    ascending_tiebreak_fields: tuple[str, ...] = ()

    def __init__(self) -> None:
        if not hasattr(self, "model"):
            raise NotImplementedError("Subclasses must define class variable 'model'")
        self._assert_list_query_fields()

    def _assert_list_query_fields(self) -> None:
        """Fail at construction on a misdeclared column, not with a 500 on the first
        request that uses it."""
        orderable_fields = (
            *self.sortable_fields,
            *((self.default_order_by,) if self.default_order_by else ()),
        )
        for field in orderable_fields:
            attribute = getattr(self.model, field, None)
            expression = getattr(attribute, "expression", None)
            # A hybrid property or a relationship has an `.expression` too, but
            # `build_order_by` cannot sort by it.
            if not isinstance(expression, ColumnClause):
                raise TypeError(
                    f"{self.model.__name__} has no orderable attribute '{field}'"
                )

        for field in self.ascending_tiebreak_fields:
            if field not in orderable_fields:
                raise TypeError(
                    f"{self.model.__name__}.{field} has an ascending tiebreak "
                    "but is not sortable"
                )

        for field in self.searchable_fields:
            attribute = getattr(self.model, field, None)
            column_type = getattr(getattr(attribute, "expression", None), "type", None)
            if column_type is None:
                raise TypeError(
                    f"{self.model.__name__} has no searchable attribute '{field}'"
                )
            if not isinstance(column_type, String) or isinstance(column_type, SAEnum):
                raise TypeError(
                    f"{self.model.__name__}.{field} must be a text column to be "
                    "searchable"
                )

    @staticmethod
    def _ensure_commit_allowed(session: AsyncSession) -> None:
        # A direct commit would end the UoW's transaction while the UoW still
        # believes it is open.
        if session.info.get("uow_active"):
            raise RuntimeError(
                "commit=True inside an active UnitOfWork: the UoW owns the "
                "transaction. Call the repository with commit=False and let "
                "the UoW commit."
            )

    def _scope_filters(self, filters: dict[str, Any]) -> dict[str, Any]:
        """Default filters of every read and every filtered write of this repository."""
        return filters

    def _related_search(self) -> Sequence[RelatedSearch]:
        """Tables the list search reads beyond `searchable_fields`. Server-chosen, never
        client input."""
        return ()

    def _apply_list_filters(
        self, query: ListQuery, *statements: Select[Any]
    ) -> list[Select[Any]]:
        """Each statement with the WHERE clauses of `query` and, while it searches, the
        `_related_search` joins.

        The hook is read once: two reads of an `aliased()` target would be an
        implicit cross join. Pass statements after `filter_by`, which otherwise
        reads the last joined table.
        """
        related = self._related_search()
        where = query.build_where_clauses(
            self.model,
            self.searchable_fields,
            [column for search in related for column in search.columns],
        )
        filtered = []
        for statement in statements:
            if query.has_search:
                for search in related:
                    statement = statement.outerjoin(search.target, search.onclause)
            filtered.append(statement.where(*where))
        return filtered

    async def create(
        self, session: AsyncSession, data: dict[str, Any], commit: bool = False
    ) -> T:
        if commit:
            self._ensure_commit_allowed(session)
        try:
            instance = self.model(**data)
            session.add(instance)
            if commit:
                await session.commit()
                await session.refresh(instance)
                logger.debug(
                    "%s created successfully [Committed].", self.model.__name__
                )
            else:
                logger.debug(
                    "%s created [Staged, pending commit].", self.model.__name__
                )
            return instance
        except (IntegrityError, SQLAlchemyError):
            if commit:
                await session.rollback()
            raise

    async def xact_lock(self, session: AsyncSession, key: str) -> None:
        await advisory_xact_lock(session, self._namespaced_lock_key(key))

    async def try_xact_lock(self, session: AsyncSession, key: str) -> bool:
        """False when another transaction holds the lock."""
        return await try_advisory_xact_lock(session, self._namespaced_lock_key(key))

    def _namespaced_lock_key(self, key: str) -> str:
        table_name = getattr(self.model, "__tablename__", None)
        model_name = table_name or self.model.__name__
        return f"{model_name}:{key}"

    async def exists(
        self, session: AsyncSession, strict_single: bool = False, **filters: Any
    ) -> bool:
        """`strict_single` also requires that exactly one row matches."""
        filters = self._scope_filters(filters)
        if strict_single:
            query = select(1).select_from(self.model).filter_by(**filters).limit(2)
            rows = (await session.execute(query)).all()
            return len(rows) == 1
        else:
            subquery = select(1).select_from(self.model).filter_by(**filters).limit(1)
            query = select(subquery.exists())
            return bool(await session.scalar(query))

    async def get_single(
        self,
        session: AsyncSession,
        eager: EagerLoadSequence | None = None,
        for_update: bool = False,
        populate_existing: bool = False,
        **filters: Any,
    ) -> T | None:
        """Retrieve a single record.

        `for_update=True` locks the row FOR NO KEY UPDATE and reads it fresh.
        `populate_existing=True` overwrites an instance the session already holds,
        its related objects included.
        """
        filters = self._scope_filters(filters)
        query = select(self.model).filter_by(**filters).limit(1)

        if eager:
            query = query.options(*eager)
        if for_update:
            query = self._apply_for_update(query)
        elif populate_existing:
            query = query.execution_options(populate_existing=True)

        result = await session.execute(query)
        return result.unique().scalars().first()

    async def get_list(
        self,
        session: AsyncSession,
        eager: EagerLoadSequence | None = None,
        for_update: bool = False,
        conditions: FilterCondition | None = None,
        where: Sequence[ColumnElement[bool]] = (),
        **filters: Any,
    ) -> list[T]:
        """Retrieve records without pagination.

        `for_update=True` returns the rows by ascending primary key: callers that
        lock overlapping rows in different orders deadlock. `where` takes clauses
        the server builds, never client input.
        """
        filters = self._scope_filters(filters)
        where_clauses = (
            conditions.build_where_clauses(self.model)
            if conditions is not None and conditions.has_conditions()
            else []
        )
        query = select(self.model).filter_by(**filters).where(*where_clauses, *where)
        if eager:
            query = query.options(*eager)
        if for_update:
            query = self._apply_for_update(query).order_by(
                *(column.asc() for column in self._primary_key_columns())
            )
        else:
            query = self._apply_default_ordering(query)

        result = await session.execute(query)
        return list(result.unique().scalars().all())

    async def get_paginated_list(
        self,
        session: AsyncSession,
        page: int,
        size: int,
        eager: EagerLoadSequence | None = None,
        query: ListQuery | None = None,
        where: Sequence[ColumnElement[bool]] = (),
        **filters: Any,
    ) -> tuple[list[T], int]:
        """`where` is server-chosen, as in `get_list`."""
        if page < 1:
            raise ValueError("page must be greater than or equal to 1")
        if size < 1:
            raise ValueError("size must be greater than or equal to 1")

        filters = self._scope_filters(filters)
        list_query = query if query is not None else ListQuery()
        order_by = list_query.build_order_by(
            self.model,
            self.sortable_fields,
            self.default_order_by,
            self.ascending_tiebreak_fields,
        )
        # The count carries the same predicates, or `total` and `items` describe
        # different sets. It needs no eager joins.
        statement, count_statement = self._apply_list_filters(
            list_query,
            select(self.model).filter_by(**filters).where(*where),
            select(func.count())
            .select_from(self.model)
            .filter_by(**filters)
            .where(*where),
        )
        if eager:
            statement = statement.options(*eager)
        statement = statement.order_by(*order_by)
        statement = statement.offset((page - 1) * size).limit(size)

        result = await session.execute(statement)
        items = list(result.unique().scalars().all())

        total = int((await session.execute(count_statement)).scalar_one())

        return items, total

    async def count(
        self,
        session: AsyncSession,
        **filters: Any,
    ) -> int:
        filters = self._scope_filters(filters)
        query = select(func.count()).select_from(self.model).filter_by(**filters)
        result = await session.execute(query)
        count_value = result.scalar_one()
        return int(count_value)

    async def update(
        self,
        session: AsyncSession,
        data: dict[str, Any],
        commit: bool = False,
        **filters: Any,
    ) -> T | None:
        """Update the one record the filters match; None when they match nothing.

        Several matches raise MultipleResultsFound and change nothing. The row is
        read locked and fresh, so the filters hold at the write. That unloads
        relationships loaded before: read the row again with `eager` to use them.
        """
        if commit:
            self._ensure_commit_allowed(session)
        # On the caller's own filters: seeding the scope first would make a
        # filter-less call look filtered.
        self._ensure_filters_present(filters)
        filters = self._scope_filters(filters)
        # A scope may consume a sentinel and leave the write without a
        # predicate.
        self._ensure_filters_present(filters)
        # setattr with a mistyped key would attach a plain attribute the flush
        # ignores. Hybrid and Python properties are refused, setters included.
        unknown_fields = set(data) - set(sqlalchemy_inspect(self.model).attrs.keys())
        if unknown_fields:
            raise ValueError(
                f"Unknown fields for {self.model.__name__}: {sorted(unknown_fields)}"
            )
        try:
            result = await session.execute(self._locked_select(filters))
            instance: T | None = result.unique().scalar_one_or_none()
            if instance:
                for key, value in data.items():
                    setattr(instance, key, value)
                if commit:
                    await session.commit()
                    await session.refresh(instance)
                    logger.debug(
                        "%s updated successfully [Committed].", self.model.__name__
                    )
                else:
                    logger.debug(
                        "%s updated [Staged, pending commit].", self.model.__name__
                    )
                return instance

            logger.debug(
                "%s update skipped [NotFound]. filters=%s",
                self.model.__name__,
                sorted(filters),
            )
            return None
        except (IntegrityError, SQLAlchemyError):
            if commit:
                await session.rollback()
            raise

    async def delete(
        self, session: AsyncSession, commit: bool = False, **filters: Any
    ) -> T | None:
        """Delete the one record the filters match; several raise MultipleResultsFound."""
        if commit:
            self._ensure_commit_allowed(session)
        self._ensure_filters_present(filters)
        filters = self._scope_filters(filters)
        try:
            result = await session.execute(
                self._locked_select(filters, key_share=False)
            )
            instance: T | None = result.unique().scalar_one_or_none()
            if instance:
                await session.delete(instance)
                if commit:
                    await session.commit()
                    logger.debug(
                        "%s deleted successfully [Committed].", self.model.__name__
                    )
                else:
                    logger.debug(
                        "%s deleted [Staged, pending commit].", self.model.__name__
                    )
                return instance
            return None
        except (IntegrityError, SQLAlchemyError):
            if commit:
                await session.rollback()
            raise

    def _locked_select(
        self, filters: dict[str, Any], *, key_share: bool = True
    ) -> Select[Any]:
        # The flush writes by primary key alone, so only the lock keeps the
        # filters true until then.
        return self._apply_for_update(
            select(self.model).filter_by(**filters), key_share=key_share
        )

    @staticmethod
    def _ensure_filters_present(filters: dict[str, Any]) -> None:
        if not filters:
            raise ValueError("At least one filter must be provided for update/delete")

    def _primary_key_columns(self) -> tuple[ColumnElement[Any], ...]:
        # SQLAlchemy's stubs type __table__ too narrowly for
        # .primary_key.columns.
        table = cast(Table, self.model.__table__)
        return tuple(
            cast("ColumnElement[Any]", column) for column in table.primary_key.columns
        )

    def _apply_for_update(
        self, query: Select[Any], *, key_share: bool = True
    ) -> Select[Any]:
        """Lock the rows of the model's own table and read them fresh: an instance the
        session holds would keep values older than the lock.

        `key_share` takes FOR NO KEY UPDATE, the lock an UPDATE takes itself. Only a
        hard delete needs FOR UPDATE, under which two transactions that each
        inserted a child row deadlock.
        """
        return query.with_for_update(
            of=self._primary_key_columns(), key_share=key_share
        ).execution_options(populate_existing=True)

    def _apply_default_ordering(
        self,
        query: Any,
        order: SortOrder = "desc",
    ) -> Any:
        order_by = getattr(self.model, "created_at", None)
        if order_by is None:
            order_by = getattr(self.model, "id", None)
        if order_by is None:
            return query
        if order == "asc":
            return query.order_by(order_by.asc())
        return query.order_by(order_by.desc())


class SoftDeleteRepository(BaseRepository[T], Generic[T]):
    """Repository whose reads and writes ignore soft-deleted rows by default."""

    def __init__(self) -> None:
        super().__init__()
        self._assert_softdelete_fields()

    def _scope_filters(self, filters: dict[str, Any]) -> dict[str, Any]:
        # An explicit `is_deleted=True` still reads the soft-deleted rows.
        if filters.get("is_deleted") is ANY_STATE:
            filters.pop("is_deleted")
        else:
            filters.setdefault("is_deleted", False)
        return filters

    async def delete(
        self, session: AsyncSession, commit: bool = False, **filters: Any
    ) -> T | None:
        """Soft delete the one record the filters match; several raise
        MultipleResultsFound."""
        self._ensure_filters_present(filters)
        if commit:
            self._ensure_commit_allowed(session)
        filters = self._scope_filters(filters)
        # `ANY_STATE` is a read opt-out, never permission for an unfiltered
        # write.
        self._ensure_filters_present(filters)
        try:
            result = await session.execute(self._locked_select(filters))
            instance: T | None = result.unique().scalar_one_or_none()
            if instance:
                # T is not bound to SoftDeleteMixin; _assert_softdelete_fields()
                # checked the fields.
                cast(SoftDeleteMixin, instance).is_deleted = True
                cast(SoftDeleteMixin, instance).deleted_at = get_utc_now()
                if commit:
                    await session.commit()
                    await session.refresh(instance)
                    logger.debug(
                        "%s soft-deleted successfully [Committed].", self.model.__name__
                    )
                else:
                    logger.debug(
                        "%s soft-deleted [Staged, pending commit].", self.model.__name__
                    )
                return instance
            return None
        except (IntegrityError, SQLAlchemyError):
            if commit:
                await session.rollback()
            raise

    async def batch_soft_delete(
        self,
        session: AsyncSession,
        filters: FilterCondition,
        commit: bool = False,
    ) -> int:
        if commit:
            self._ensure_commit_allowed(session)
        if not filters.has_conditions():
            raise ValueError("At least one filter condition must be provided")
        merged = replace(filters, eq=self._scope_filters(dict(filters.eq)))
        try:
            stmt = update(self.model).values(is_deleted=True, deleted_at=get_utc_now())
            for clause in merged.build_where_clauses(self.model):
                stmt = stmt.where(clause)

            result = await session.execute(stmt)
            count = int(result.rowcount) if hasattr(result, "rowcount") else 0

            if commit:
                await session.commit()
                logger.debug(
                    "%s batch soft-deleted %d record(s) [Committed].",
                    self.model.__name__,
                    count,
                )
            else:
                logger.debug(
                    "%s batch soft-deleted %d record(s) [Staged, pending commit].",
                    self.model.__name__,
                    count,
                )
            return count
        except SQLAlchemyError as error:
            if commit:
                await session.rollback()
            logger.error(
                "Batch soft-delete failed for %s: %s",
                self.model.__name__,
                describe_error(error),
            )
            raise

    def _assert_softdelete_fields(self) -> None:
        if not hasattr(self.model, "is_deleted") or not hasattr(
            self.model, "deleted_at"
        ):
            raise TypeError(
                f"{self.model.__name__} must define 'is_deleted' and 'deleted_at' for SoftDeleteRepository"
            )
