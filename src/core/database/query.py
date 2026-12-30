from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any, Literal, NamedTuple, cast

from sqlalchemy import (
    Date,
    SQLColumnExpression,
    and_,
    func,
    inspect,
    literal_column,
    or_,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.sql.elements import ColumnElement, UnaryExpression
from sqlalchemy.sql.expression import ColumnClause

from src.core.database.filters import FilterCondition
from src.core.errors.exceptions import FilteringError

SortOrder = Literal["asc", "desc"]

_ESCAPE_CHAR = "\\"


def escape_like_literal(value: str) -> str:
    """Escape LIKE metacharacters so user input is matched literally."""
    return (
        value.replace(_ESCAPE_CHAR, _ESCAPE_CHAR * 2)
        .replace("%", f"{_ESCAPE_CHAR}%")
        .replace("_", f"{_ESCAPE_CHAR}_")
    )


# The count of words multiplies the work per row.
MAX_SEARCH_WORDS = 5


def fold_yo(text: str) -> str:
    """People type both for one letter."""
    return text.replace("ё", "е").replace("Ё", "Е")


def searchable_text(
    column: SQLColumnExpression[Any],
) -> SQLColumnExpression[Any]:
    """The text the search matches. The alphabets are literals, not bound parameters:
    under a generic plan a trigram index over this expression matches only the same
    spelling."""
    return func.translate(column, literal_column("'Ёё'"), literal_column("'Ее'"))


def search_words(term: str) -> list[str]:
    """The distinct words of a search, case ignored, at most `MAX_SEARCH_WORDS`."""
    # `lower`, not `casefold`: `ß` -> `ss` would merge two words `ILIKE` tells
    # apart.
    words: dict[str, str] = {}
    for word in fold_yo(term).split():
        words.setdefault(word.lower(), word)
    return list(words.values())[:MAX_SEARCH_WORDS]


class RelatedSearch(NamedTuple):
    """A table the list search reads beyond the model's own columns, joined `LEFT OUTER`
    only while a search is active. The join must reach at most one row per model row
    (a parent, never a child collection), or the page and its count multiply."""

    target: Any
    onclause: ColumnElement[bool]
    columns: Sequence[SQLColumnExpression[Any]]


@dataclass(frozen=True, slots=True)
class ListQuery:
    """Search, date range, ordering and conditions of a list.

    `order_by` and `search` come from client input, so the repository supplies the
    allowed columns.
    """

    search: str | None = None
    date_from: date | datetime | None = None
    date_to: date | datetime | None = None
    date_field: str = "created_at"
    order_by: str | None = None
    order: SortOrder = "desc"
    conditions: FilterCondition | None = None
    # The calendar a bare date or a naive datetime bound is read in. A service
    # whose users think in local days passes theirs.
    local_timezone: tzinfo = UTC

    @property
    def has_search(self) -> bool:
        return bool(search_words(self.search or ""))

    def build_where_clauses(
        self,
        model: type[DeclarativeBase],
        searchable_fields: Sequence[str],
        related_search_columns: Sequence[SQLColumnExpression[Any]] = (),
    ) -> list[ColumnElement[bool]]:
        """`related_search_columns` belong to the tables a `RelatedSearch` joins; the
        caller adds the joins."""
        clauses: list[ColumnElement[bool]] = []

        if self.conditions is not None and self.conditions.has_conditions():
            clauses.extend(self.conditions.build_where_clauses(model))

        clauses.extend(self._build_date_clauses(model))

        search_clause = self._build_search_clause(
            model, searchable_fields, related_search_columns
        )
        if search_clause is not None:
            clauses.append(search_clause)

        return clauses

    def _build_date_clauses(
        self, model: type[DeclarativeBase]
    ) -> list[ColumnElement[bool]]:
        if self.date_from is None and self.date_to is None:
            return []

        column = getattr(model, self.date_field, None)
        # Comparing a hybrid property or a relationship can raise a foreign
        # exception or silently build unintended SQL.
        if column is None or not isinstance(
            getattr(column, "expression", None), ColumnClause
        ):
            raise FilteringError("Date filtering is not supported for this resource")

        # A naive bound compared with an aware one raises TypeError, a 500, so
        # both become UTC instants first. A bare `date_to` names a whole day: an
        # exclusive bound at the next midnight. A `Date` column is compared with
        # days, or the driver would cut a UTC instant to another local day.
        holds_days = isinstance(column.expression.type, Date)
        upper_is_exclusive = not (
            holds_days or self.date_to is None or isinstance(self.date_to, datetime)
        )
        lower: date | None = None
        upper: date | None = None
        try:
            if self.date_from is not None:
                lower = (
                    self._to_day(self.date_from)
                    if holds_days
                    else self._to_utc(self.date_from, next_day=False)
                )
            if self.date_to is not None:
                upper = (
                    self._to_day(self.date_to)
                    if holds_days
                    else self._to_utc(self.date_to, next_day=True)
                )
        except OverflowError:
            raise FilteringError(
                "Date range is outside the supported calendar"
            ) from None

        if lower is not None and upper is not None:
            if lower > upper or (upper_is_exclusive and lower == upper):
                raise FilteringError("Date range start must not be later than its end")

        clauses: list[ColumnElement[bool]] = []
        if lower is not None:
            clauses.append(column >= lower)
        if upper is not None:
            clauses.append(column < upper if upper_is_exclusive else column <= upper)
        return clauses

    def _to_day(self, bound: date | datetime) -> date:
        """The day in `local_timezone` a bound falls on."""
        if not isinstance(bound, datetime):
            return bound
        if bound.tzinfo is None:
            return bound.date()
        return bound.astimezone(self.local_timezone).date()

    def _to_utc(self, bound: date | datetime, *, next_day: bool) -> datetime:
        """The UTC instant a bound stands for.

        A bare date is local midnight of that day, or of the day after with
        `next_day`. Raises OverflowError at the ends of the calendar.
        """
        if isinstance(bound, datetime):
            moment = bound
        else:
            moment = datetime.combine(bound, time.min)
            if next_day:
                moment += timedelta(days=1)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=self.local_timezone)
        return moment.astimezone(UTC)

    def _build_search_clause(
        self,
        model: type[DeclarativeBase],
        searchable_fields: Sequence[str],
        related_search_columns: Sequence[SQLColumnExpression[Any]],
    ) -> ColumnElement[bool] | None:
        """Every word must be found in some searchable column, so "Ivan Petrov" finds a
        row whose first and last name hold one word each."""
        words = search_words(self.search or "")
        if not words:
            return None
        columns = [
            *(getattr(model, field) for field in searchable_fields),
            *related_search_columns,
        ]
        if not columns:
            raise FilteringError("Search is not supported for this resource")

        return and_(
            *(
                or_(
                    *(
                        searchable_text(column).ilike(
                            f"%{escape_like_literal(word)}%", escape=_ESCAPE_CHAR
                        )
                        for column in columns
                    )
                )
                for word in words
            )
        )

    def build_order_by(
        self,
        model: type[DeclarativeBase],
        sortable_fields: Sequence[str],
        default_order_by: str | None,
        ascending_tiebreak_fields: Sequence[str] = (),
    ) -> list[UnaryExpression[Any]]:
        """Build the ORDER BY clauses, always ending with the primary key: without it
        limit/offset pagination over a non-unique column duplicates and skips rows.

        It follows the query's direction, except under a field of
        `ascending_tiebreak_fields`: a priority is read top first, and inside one
        rank the oldest row first.
        """
        field, column = self._resolve_order_column(
            model, sortable_fields, default_order_by
        )
        clauses: list[UnaryExpression[Any]] = []
        if column is not None:
            clauses.append(self._directed(column))
        tiebreak_order: SortOrder = (
            "asc" if field in ascending_tiebreak_fields else self.order
        )

        # By name: the ORM annotates the mapped column, so it is never the same
        # object as the one in `primary_key`, and `==` builds SQL. A fallback
        # `created_at` that is not a column has no name.
        chosen = column.expression if column is not None else None
        chosen_name = getattr(chosen, "name", None)
        for primary_key_column in inspect(model).primary_key:
            if chosen_name is not None and primary_key_column.name == chosen_name:
                continue
            clauses.append(self._directed(primary_key_column, tiebreak_order))

        return clauses

    def _resolve_order_column(
        self,
        model: type[DeclarativeBase],
        sortable_fields: Sequence[str],
        default_order_by: str | None,
    ) -> tuple[str | None, Any]:
        """`(None, None)` when the model has no column to fall back to."""
        if self.order_by is not None:
            if self.order_by not in sortable_fields:
                raise FilteringError("Ordering by the requested field is not supported")
            return self.order_by, getattr(model, self.order_by)

        for candidate in (default_order_by, "created_at"):
            if candidate is None:
                continue
            column = getattr(model, candidate, None)
            if column is not None:
                return candidate, column
        return None, None

    def _directed(
        self, column: Any, order: SortOrder | None = None
    ) -> UnaryExpression[Any]:
        """Order one column, NULLs last.

        `NULLS LAST` is added only where a NULL can occur: `DESC NULLS LAST` does
        not match a plain btree scanned backwards and would turn an index scan into
        a sort.
        """
        direction = order if order is not None else self.order
        ordered = column.asc() if direction == "asc" else column.desc()
        if _may_be_null(column):
            ordered = ordered.nulls_last()
        # SQLAlchemy types `.asc()` and `.nulls_last()` as the looser
        # `ColumnOperators`.
        return cast(UnaryExpression[Any], ordered)


def _may_be_null(column: Any) -> bool:
    expression = getattr(column, "expression", column)
    return getattr(expression, "nullable", None) is not False
