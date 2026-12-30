from typing import Annotated, Any, Final, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    StringConstraints,
    field_validator,
)

from src.core.utils.security import normalize_email
from src.core.validations import (
    PASSWORD_MAX_LENGTH,
    PASSWORD_MIN_LENGTH,
    STRONG_PASSWORD_VALIDATOR,
)

T = TypeVar("T")


class Base(BaseModel):
    model_config = ConfigDict(
        from_attributes=True, use_enum_values=True, extra="forbid"
    )


class SuccessResponse(Base):
    success: bool


class TokenModel(Base):
    access_token: str
    # None once TokenCookieResponder moved it into an httponly cookie.
    refresh_token: str | None = None
    # Set only under the cookie transport: a cross-origin SPA cannot read the
    # API-origin csrf_token cookie, but must echo its value in X-CSRF-Token.
    csrf_token: str | None = None


class EmailNormalizationMixin(BaseModel):
    # Only a field under one of these names is normalized; a model that calls it
    # anything else silently gets nothing, so add the name here.
    @field_validator("email", "new_email", mode="before", check_fields=False)
    @classmethod
    def _normalize_email(cls, v: str | EmailStr) -> str:
        return normalize_email(str(v))


Password = Annotated[str, Field(max_length=PASSWORD_MAX_LENGTH)]
"""Any password a client sends: the ceiling keeps an oversized one from the hasher."""

# A signed token is a few hundred characters.
ONE_TIME_TOKEN_MAX_LENGTH: Final[int] = 2048
OneTimeToken = Annotated[str, Field(max_length=ONE_TIME_TOKEN_MAX_LENGTH)]


class StrongPasswordValidationMixin(BaseModel):
    @field_validator("password", check_fields=False)
    @classmethod
    def validate_password(cls, value: str) -> str:
        if not STRONG_PASSWORD_VALIDATOR.match(value):
            raise ValueError(
                f"Password must be {PASSWORD_MIN_LENGTH}-{PASSWORD_MAX_LENGTH} characters long and contain at least one lowercase letter, one uppercase letter, one digit, and one non-alphanumeric non-space character. Printable ASCII characters are allowed."
            )
        return value


def _hide_null_from_schema(schema: dict[str, Any]) -> None:
    branches = schema.pop("anyOf", None)
    if branches is not None:
        kept = [branch for branch in branches if branch != {"type": "null"}]
        if len(kept) == 1:
            schema.update(kept[0])
        else:
            schema["anyOf"] = kept
    if "default" in schema and schema["default"] is None:
        del schema["default"]


PatchField = Annotated[T | None, Field(json_schema_extra=_hide_null_from_schema)]
"""A PATCH field that may be omitted but must not be null.

Declare it as `name: PatchField[X] = None`, with constraints inside:
`PatchField[Annotated[str, Field(min_length=2)]]`. The model still needs a
validator that refuses an explicit null: this alias changes only the published
schema. `X | SkipJsonSchema[None]` hides null as well, but as a real union it
reports every error once per branch.
"""


TrimmedStr = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        pattern=r"^[^\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]*$",
    ),
]
"""Free text a person types: stripped, not blank, no control characters.

A NUL fails PostgreSQL's text input with a 500, a line break or an escape sequence
corrupts whatever prints it, and a bidi control makes a name render in another
order than the one stored. Limits go outside, `Annotated[TrimmedStr,
Field(max_length=100)]`; an outer `pattern=` or `min_length=0` replaces the
built-in one and drops that guard.
"""


TrimmedText = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        pattern=(
            r"^[^\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]*$"
        ),
    ),
]
"""`TrimmedStr` for text that may span lines: tab, line feed and carriage return
pass."""


NulFreeStr = Annotated[str, StringConstraints(pattern=r"^[^\x00]*$")]
"""Text kept exactly as sent, blank included, but for the NUL PostgreSQL refuses: a
note body, a filter value. A name or a title is `TrimmedStr`."""
