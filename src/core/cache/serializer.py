from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
import json
from typing import Any, TypeVar
from uuid import UUID

from pydantic import BaseModel, Secret, SecretBytes, SecretStr, TypeAdapter

T = TypeVar("T")

# `Secret[...]` leaves no class in its schema, only this function.
_secret_schema: Any = TypeAdapter(Secret[int]).core_schema
_SERIALIZE_SECRET = _secret_schema["serialization"]["function"]

# functools.lru_cache's stub types __call__ as accepting only Hashable, which
# type[Any] does not satisfy under strict mypy - a plain dict cache sidesteps that.
_adapters: dict[type[Any], TypeAdapter[Any]] = {}


def _refuse_lossy_fields(model: Any, schema: Any, name: str = "") -> None:
    # Not `dict`: a model with `defer_build` has a stand-in here that builds the
    # schema when it is read.
    if isinstance(schema, Mapping):
        secret = schema.get("cls")
        if isinstance(secret, type) and issubclass(secret, (SecretStr, SecretBytes)):
            raise TypeError(f"Cache cannot store {model}: it holds a {secret.__name__}")
        if schema.get("function") is _SERIALIZE_SECRET:
            raise TypeError(f"Cache cannot store {model}: it holds a Secret")
        # `exclude` and `exclude_if` alike; a dataclass field carries its own name.
        if any(key.startswith("serialization_exclude") for key in schema):
            excluded = schema.get("name", name)
            raise TypeError(f"Cache cannot store {model}: it excludes {excluded!r}")
        for key, item in schema.items():
            _refuse_lossy_fields(model, item, str(key))
    elif isinstance(schema, (list, tuple)):
        for item in schema:
            _refuse_lossy_fields(model, item)


def type_adapter(model: type[Any]) -> TypeAdapter[Any]:
    """
    The codec of a cached type.

    Raises `TypeError` for a type whose dump is not its value: a hit would return the
    mask of a secret, or an excluded field's default, as if it were the original.
    """
    if model not in _adapters:
        adapter = TypeAdapter(model)
        _refuse_lossy_fields(model, adapter.core_schema)
        _adapters[model] = adapter
    return _adapters[model]


def _encode_unknown(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return type_adapter(type(value)).dump_python(
            value, mode="json", by_alias=False, round_trip=True
        )
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (Decimal, UUID)):
        return str(value)
    raise TypeError(f"Cache cannot serialize {type(value).__name__}")


class JsonSerializer:
    """
    JSON codec for cache values.

    With `model`, the value comes back as that type. The payload names fields by
    their Python names and leaves computed ones out, so a serialization alias or a
    computed field does not make a model reject its own dump. Without it, non-string
    types (Decimal, UUID, datetime) come back as plain strings.
    """

    def dumps(self, value: Any, model: type[T] | None = None) -> str:
        if model is None:
            return json.dumps(value, default=_encode_unknown)
        return (
            type_adapter(model)
            .dump_json(value, by_alias=False, round_trip=True)
            .decode()
        )

    def loads(self, raw: str, model: type[T] | None = None) -> Any:
        if model is None:
            return json.loads(raw)
        # The dump names fields, never aliases: an alias may be another field's name.
        return type_adapter(model).validate_json(raw, by_alias=False, by_name=True)
