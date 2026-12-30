from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

from pydantic import (
    ConfigDict,
    Field,
    Secret,
    SecretBytes,
    SecretStr,
    computed_field,
)
from pydantic.dataclasses import dataclass
import pytest

from src.core.cache.serializer import JsonSerializer, type_adapter
from src.core.schemas import Base


class SampleModel(Base):
    id: UUID
    created_at: datetime
    amount: Decimal


def test_dumps_and_loads_plain_payload() -> None:
    serializer = JsonSerializer()

    raw = serializer.dumps({"a": 1, "b": ["x"]})

    assert serializer.loads(raw) == {"a": 1, "b": ["x"]}


def test_dumps_pydantic_model_and_loads_typed() -> None:
    serializer = JsonSerializer()
    model = SampleModel(
        id=uuid4(),
        created_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
        amount=Decimal("10.50"),
    )

    raw = serializer.dumps(model)
    restored = serializer.loads(raw, SampleModel)

    assert restored == model
    assert isinstance(restored.amount, Decimal)


class Section(Base):
    model_config = ConfigDict(extra="forbid")

    full_name: str = Field(serialization_alias="fullName")
    nick: str = Field(alias="nickName")
    tags: set[str]
    prices: dict[int, Decimal]
    lasts: timedelta

    @computed_field  # type: ignore[prop-decorator]
    @property
    def initial(self) -> str:
        return self.full_name[0]


def test_a_model_reads_its_own_dump_back() -> None:
    """An alias the model only writes, or a computed field under extra="forbid",
    would make every hit a miss; the declared types must survive JSON."""
    serializer = JsonSerializer()
    section = Section(
        full_name="Ada",
        nickName="A",
        tags={"x"},
        prices={1: Decimal("1.10")},
        lasts=timedelta(days=1),
    )

    for value, model in ((section, Section), ([section], list[Section])):
        assert serializer.loads(serializer.dumps(value, model), model) == value
    assert serializer.loads(serializer.dumps(section), Section) == section


class Crossed(Base):
    """`title` is filled from the source's `name`, which is a field here too."""

    name: str
    title: str = Field(validation_alias="name")


def test_an_alias_equal_to_another_field_does_not_swap_the_values() -> None:
    serializer = JsonSerializer()
    value = Crossed.model_construct(name="Ada", title="Countess")

    assert serializer.loads(serializer.dumps(value, Crossed), Crossed) == value


class WithSecret(Base):
    keys: list[SecretStr | None] = []


class WithExcluded(Base):
    note: str = Field("", exclude=True)


class WithConditional(Base):
    note: str = Field("", exclude_if=lambda value: value == "")


class Deferred(Base):
    model_config = ConfigDict(defer_build=True)

    note: str = Field("", exclude=True)


class SecretNumber(Secret[int]):
    pass


@dataclass
class ExcludingDataclass:
    note: str = Field("", exclude=True)


@pytest.mark.parametrize(
    ("model", "reason"),
    [
        (WithSecret, "SecretStr"),
        (dict[str, SecretBytes], "SecretBytes"),
        (WithExcluded, "'note'"),
        (list[WithExcluded], "'note'"),
        (WithConditional, "'note'"),
        (ExcludingDataclass, "'note'"),
        (Deferred, "'note'"),
        (Secret[int], "Secret"),
        (list[SecretNumber], "Secret"),
    ],
)
def test_a_type_whose_dump_is_not_its_value_is_refused(
    model: type, reason: str
) -> None:
    """Dumped, the secret is a row of asterisks and the excluded field is gone; the
    reader of a hit would get either as the real value."""
    with pytest.raises(TypeError, match=reason):
        type_adapter(model)


def test_an_undeclared_value_is_refused_the_same_way() -> None:
    with pytest.raises(TypeError, match="SecretStr"):
        JsonSerializer().dumps({"user": WithSecret(keys=[SecretStr("hunter2")])})


def test_loads_without_model_returns_plain_payload() -> None:
    serializer = JsonSerializer()

    raw = serializer.dumps({"amount": Decimal("1.25")})

    assert serializer.loads(raw) == {"amount": "1.25"}


def test_dumps_rejects_unserializable_value() -> None:
    serializer = JsonSerializer()

    with pytest.raises(TypeError, match="cannot serialize"):
        serializer.dumps(object())
