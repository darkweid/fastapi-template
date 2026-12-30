from collections.abc import Callable
import traceback
from typing import Any

from aiohttp import ClientResponseError, RequestInfo
from aiosmtplib import SMTPDataError, SMTPRecipientRefused, SMTPRecipientsRefused
from asyncpg.exceptions import (
    InterfaceError as AsyncpgInterfaceError,
    UniqueViolationError,
)
from botocore.exceptions import ClientError, EndpointConnectionError
from fastapi import FastAPI
from fastapi.exceptions import ResponseValidationError
from fastapi.testclient import TestClient
from multidict import CIMultiDict, CIMultiDictProxy
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
)
from pydantic_core import PydanticCustomError
import pytest
from redis.exceptions import ResponseError
from sqlalchemy.exc import (
    DBAPIError,
    InterfaceError,
    OperationalError,
    PendingRollbackError,
    StatementError,
    TimeoutError as PoolTimeoutError,
)
from yarl import URL

from src.core.errors.describe import (
    describe_database_error,
    describe_error,
    is_database_outage,
    reportable,
    scrub,
)
from src.core.errors.exceptions import InfrastructureException
from src.core.errors.scrubbed import ScrubbedError

SECRET = "secret@example.com"


class DriverError(Exception):
    def __init__(self, sqlstate: str | None = None) -> None:
        super().__init__(f"invalid input for query argument $1: '{SECRET}'")
        self.sqlstate = sqlstate


class AsyncpgDataError(Exception):
    pass


def database_error(sqlstate: str | None = None, **options: bool) -> DBAPIError:
    return DBAPIError("SELECT 1", None, DriverError(sqlstate), **options)


def validation_error() -> ValidationError:
    class Payload(BaseModel):
        age: int

    with pytest.raises(ValidationError) as caught:
        Payload.model_validate({"age": SECRET})
    return caught.value


RAW_CLIENT_ERRORS = [
    ClientResponseError(
        RequestInfo(
            URL(f"https://api.invalid/{SECRET}"), "GET", CIMultiDictProxy(CIMultiDict())
        ),
        (),
        status=500,
    ),
    UniqueViolationError(f"duplicate key ({SECRET})"),
    AsyncpgInterfaceError(f"cannot use {SECRET}"),
    EndpointConnectionError(endpoint_url=f"https://bucket.invalid/{SECRET}"),
    ClientError({"Error": {"Message": SECRET}}, "GetObject"),
    # The codec quotes a character, and the error holds the whole text.
    UnicodeError(f"label too long: {SECRET}"),
]

ECHOING = [
    database_error(),
    StatementError(f"bad value {SECRET}", "SELECT 1", None, None),
    PendingRollbackError(f"Original exception was: {SECRET}"),
    validation_error(),
    ResponseValidationError([{"loc": ("response",), "input": SECRET}]),
    SMTPRecipientsRefused([SMTPRecipientRefused(550, "no such user", SECRET)]),
    ResponseError(f"unknown command 'SET {SECRET}'"),
    SMTPDataError(550, f"no such user {SECRET}"),
    *RAW_CLIENT_ERRORS,
]


@pytest.mark.parametrize(
    "sqlstate", ["08001", "08006", "08P01", "57P01", "57P02", "57P03", "57P05", "53300"]
)
def test_an_unreachable_database_is_an_outage(sqlstate: str) -> None:
    assert is_database_outage(database_error(sqlstate)) is True


def test_an_outage_without_an_sqlstate() -> None:
    assert is_database_outage(database_error(connection_invalidated=True)) is True
    assert is_database_outage(OperationalError("c", None, Exception())) is True
    assert is_database_outage(PoolTimeoutError("QueuePool limit")) is True


@pytest.mark.parametrize("sqlstate", ["28P01", "3D000", "57014", "53200", None])
def test_a_refusal_is_not_an_outage(sqlstate: str | None) -> None:
    """A wrong password is a misconfiguration and a statement timeout a slow
    query: answering 503 to either hides it behind a retry."""
    assert is_database_outage(database_error(sqlstate)) is False


@pytest.mark.parametrize("cls", [DBAPIError, OperationalError])
def test_a_dropped_database_is_not_an_outage(cls: type[DBAPIError]) -> None:
    """The server closes the connection too, so the driver calls it a disconnect."""
    error = cls("q", None, DriverError("57P04"), connection_invalidated=True)

    assert is_database_outage(error) is False


def test_an_interface_error_is_not_an_outage() -> None:
    """asyncpg's DataError derives from InterfaceError, so the class says nothing."""
    assert is_database_outage(InterfaceError("q", None, DriverError())) is False


def test_a_statement_that_never_reached_the_driver_is_not_an_outage() -> None:
    assert is_database_outage(StatementError("bad", "SELECT 1", None, None)) is False


def test_a_database_error_is_named_by_its_classes_and_state() -> None:
    error = database_error("22000")
    assert error.orig is not None
    error.orig.__cause__ = AsyncpgDataError(SECRET)

    assert describe_database_error(error) == (
        "DBAPIError driver=AsyncpgDataError sqlstate=22000"
    )


@pytest.mark.parametrize("error", ECHOING, ids=lambda error: type(error).__name__)
def test_no_description_or_stand_in_quotes_the_input(error: Exception) -> None:
    assert SECRET in str(error)
    assert SECRET not in describe_error(error)

    for stand_in in (scrub(error), reportable(error)):
        assert isinstance(stand_in, ScrubbedError)
        assert SECRET not in "".join(traceback.format_exception(stand_in))


def test_a_project_exception_keeps_its_own_message() -> None:
    assert describe_error(InfrastructureException("S3 is disabled")) == (
        "InfrastructureException: S3 is disabled"
    )


def test_an_ordinary_error_is_reportable_as_itself() -> None:
    error = RuntimeError("boom")

    assert reportable(error) is error


def wrapping(cause: BaseException | None, context: bool = False) -> RuntimeError:
    error = RuntimeError("wrapped")
    error.__context__ = database_error() if context else None
    if cause is not None or not context:
        error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    "error",
    [
        wrapping(database_error()),
        wrapping(ExceptionGroup("several", [database_error()])),
        wrapping(None, context=True),
    ],
    ids=["cause", "group", "context"],
)
def test_an_error_printed_with_an_echoing_one_is_replaced(error: RuntimeError) -> None:
    """The text leaves with the chain, not with the error on top of it."""
    assert SECRET in "".join(traceback.format_exception(error))

    stand_in = reportable(error)

    assert SECRET not in "".join(traceback.format_exception(stand_in))
    assert "DBAPIError driver=DriverError" in str(stand_in)


@pytest.mark.parametrize(
    "cause", RAW_CLIENT_ERRORS, ids=lambda error: type(error).__name__
)
def test_a_client_error_under_another_one_is_replaced(cause: Exception) -> None:
    stand_in = reportable(wrapping(cause))

    assert str(stand_in) == f"RuntimeError (from {describe_error(cause)})"
    assert SECRET not in "".join(traceback.format_exception(stand_in))


def test_a_suppressed_chain_is_not_printed_and_not_replaced() -> None:
    error = wrapping(None, context=True)
    error.__suppress_context__ = True

    assert reportable(error) is error


def test_a_cycle_in_the_chain_ends() -> None:
    first, second = RuntimeError("first"), RuntimeError("second")
    first.__cause__, second.__cause__ = second, first

    assert reportable(first) is first


def test_a_chain_longer_than_the_recursion_limit_is_walked_to_its_end() -> None:
    error: BaseException = database_error()
    for _ in range(1500):
        outer = RuntimeError("retry")
        outer.__cause__ = error
        error = outer

    assert str(reportable(error)) == (
        "RuntimeError (from RuntimeError, DBAPIError driver=DriverError)"
    )


def test_a_long_chain_keeps_its_two_ends() -> None:
    error: BaseException = database_error()
    for number in range(30):
        outer = type(f"Attempt{number}", (RuntimeError,), {})()
        outer.__cause__ = error
        error = outer

    text = str(reportable(error))

    assert "Attempt28, " in text
    assert "20 more" in text
    assert text.endswith("Attempt0, DBAPIError driver=DriverError)")


def test_a_cycle_through_a_group_ends() -> None:
    member = RuntimeError("member")
    group = ExceptionGroup("several", [member])
    member.__context__ = group

    assert reportable(group) is group


def test_a_caller_names_what_echoes_in_its_own_work() -> None:
    error = wrapping(ValueError(SECRET))

    assert reportable(error) is error
    assert str(reportable(error, (ValueError,))) == "RuntimeError (from ValueError)"


def test_a_refusal_by_a_mail_server_is_named_by_its_code() -> None:
    assert describe_error(SMTPDataError(550, SECRET)) == "SMTPDataError code=550"
    unknown = SMTPDataError(f"550 {SECRET}", "refused")  # type: ignore[arg-type]
    assert describe_error(unknown) == "SMTPDataError"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("NoSuchKey", "ClientError code=NoSuchKey"),
        ("404", "ClientError code=404"),
        (SECRET, "ClientError"),
        ("a\nb", "ClientError"),
        ("NoSuchKey\n", "ClientError"),
        ("x" * 65, "ClientError"),
        (404, "ClientError code=404"),
        (None, "ClientError"),
    ],
)
def test_an_s3_refusal_is_named_by_a_safe_code_only(
    code: object, expected: str
) -> None:
    response: Any = {"Error": {"Code": code, "Message": SECRET}}

    assert describe_error(ClientError(response, SECRET)) == expected


def test_an_s3_refusal_names_its_operation_and_status() -> None:
    response: Any = {
        "Error": {"Code": "AccessDenied", "Message": SECRET},
        "ResponseMetadata": {"HTTPStatusCode": 403},
    }

    assert describe_error(ClientError(response, "PutObject")) == (
        "ClientError code=AccessDenied operation=PutObject status=403"
    )


def test_an_s3_refusal_without_an_error_part_is_named_by_its_operation() -> None:
    assert describe_error(ClientError({}, "GetObject")) == (
        "ClientError operation=GetObject"
    )


class Line(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: int = 0
    unit: int = Field(default=0, alias="unitName")
    total: int = Field(
        default=0, validation_alias=AliasChoices("sumTotal", AliasPath("nested", 0))
    )


class Order(BaseModel):
    lines: list[Line] = []
    by_email: dict[str, Line] = {}
    by_phone: dict[int, int] = {}


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"lines": [{"amount": "x"}]}, "lines.*.amount: int_parsing"),
        ({"lines": [{"unitName": "x"}]}, "lines.*.unitName: int_parsing"),
        ({"lines": [{"sumTotal": "x"}]}, "lines.*.sumTotal: int_parsing"),
        ({"lines": [{SECRET: 1}]}, "lines.*.*: extra_forbidden"),
        ({"by_email": {SECRET: {"amount": "x"}}}, "by_email.*.amount: int_parsing"),
        ({"by_email": {SECRET: {SECRET: 1}}}, "by_email.*.*: extra_forbidden"),
        ({"by_phone": {998901234567: "x"}}, "by_phone.*: int_parsing"),
        ({"by_phone": {SECRET: 1}}, "by_phone.*.*: int_parsing"),
    ],
)
def test_a_location_holds_declared_names_only(payload: Any, expected: str) -> None:
    """A dict key and a forbidden extra field are the caller's own text."""
    with pytest.raises(ValidationError) as caught:
        Order.model_validate(payload)

    assert describe_error(caught.value) == f"Order: {expected}"


def test_an_undeclared_key_at_the_top_is_not_named() -> None:
    with pytest.raises(ValidationError) as caught:
        Line.model_validate({SECRET: 1})

    assert describe_error(caught.value) == "Line: *: extra_forbidden"


def raised(error: BaseException) -> BaseException:
    """`error` with the traceback of the place that raised it."""
    try:
        raise error
    except BaseException as caught:  # noqa: B036
        return caught


def echoed_by_the_message(secret: str) -> BaseException:
    return DBAPIError("SELECT 1", None, ValueError(secret))


def echoed_by_the_arguments(secret: str) -> BaseException:
    return UniqueViolationError("duplicate key", {"email": secret})


def echoed_by_the_cause(secret: str) -> BaseException:
    error = RuntimeError("wrapped")
    error.__cause__ = raised(UniqueViolationError(secret))
    return error


def echoed_by_the_context(secret: str) -> BaseException:
    error = RuntimeError("wrapped")
    error.__context__ = raised(UniqueViolationError(secret))
    return error


def echoed_by_a_group(secret: str) -> BaseException:
    member = raised(UniqueViolationError(secret))
    return ExceptionGroup(secret, [ExceptionGroup(secret, [member])])  # type: ignore[list-item]


def echoed_by_a_plain_neighbour(secret: str) -> BaseException:
    return ExceptionGroup(
        "several", [UniqueViolationError("duplicate"), ValueError(secret)]
    )


def echoed_by_a_note(secret: str) -> BaseException:
    cause = UniqueViolationError("duplicate key")
    cause.add_note(secret)
    error = RuntimeError("wrapped")
    error.add_note(secret)
    error.__cause__ = cause
    return error


def echoed_by_the_driver_detail(secret: str) -> BaseException:
    driver_error = UniqueViolationError("duplicate key")
    driver_error.detail = f"Key (email)=({secret}) already exists."  # type: ignore[attr-defined]
    adapted = ValueError(f"DETAIL: {driver_error.detail}")  # type: ignore[attr-defined]
    adapted.__cause__ = driver_error
    error = DBAPIError("INSERT", None, adapted)
    error.__cause__ = adapted
    return error


def echoed_by_pydantic(secret: str) -> BaseException:
    class Payload(BaseModel):
        age: int
        name: str = ""

        @field_validator("name")
        @classmethod
        def refuse(cls, value: str) -> str:
            raise PydanticCustomError("refused", "not {name}", {"name": value})

    with pytest.raises(ValidationError) as caught:
        Payload.model_validate({"age": secret, "name": secret})
    return caught.value


@pytest.mark.parametrize(
    "build",
    [
        echoed_by_the_message,
        echoed_by_the_arguments,
        echoed_by_the_cause,
        echoed_by_the_context,
        echoed_by_a_group,
        echoed_by_a_plain_neighbour,
        echoed_by_a_note,
        echoed_by_the_driver_detail,
        echoed_by_pydantic,
    ],
)
def test_no_part_of_an_error_carries_the_input_out(
    build: Callable[[str], BaseException],
) -> None:
    # Joined here: a traceback prints source lines, this file's among them.
    secret = "@".join(("somebody", "example.com"))
    error = raised(build(secret))

    for stand_in in (scrub(error), reportable(error)):
        printed = "".join(
            traceback.TracebackException.from_exception(stand_in).format()
        )
        assert secret not in printed
        assert secret not in repr(stand_in)
        assert "test_describe.py" in printed


def fail_deep_inside() -> None:
    raise KeyError(SECRET)


def fail_in_the_database() -> None:
    try:
        fail_deep_inside()
    except KeyError as error:
        raise database_error() from error


@pytest.mark.parametrize("wrap", ["cause", "group"])
def test_a_stand_in_says_where_the_fault_was(wrap: str) -> None:
    """The traceback of a wrapper or a task group ends where the fault was
    collected; the one of the fault leaves with the chain."""
    with pytest.raises(DBAPIError) as caught:
        fail_in_the_database()
    if wrap == "cause":
        error: Exception = RuntimeError("wrapped")
        error.__cause__ = caught.value
    else:
        error = ExceptionGroup("several", [caught.value])

    text = str(reportable(error))

    file = "tests/unit/src/core/errors/test_describe.py"
    database_line = fail_in_the_database.__code__.co_firstlineno + 4
    root_line = fail_deep_inside.__code__.co_firstlineno + 1
    assert (
        f"DBAPIError driver=DriverError at {file}:{database_line} fail_in_the_database"
        in text
    )
    assert f"KeyError at {file}:{root_line} fail_deep_inside" in text
    assert SECRET not in text


def test_an_error_raised_inside_a_library_is_placed_where_we_called_it() -> None:
    with pytest.raises(ValidationError) as caught:
        TypeAdapter(int).validate_python(SECRET)
    with pytest.raises(ValueError) as in_library:
        URL("http://[" + SECRET)
    error = ExceptionGroup("several", [caught.value, in_library.value])

    text = str(reportable(error))

    assert text.count("test_describe.py:") == 2, text


class Row(BaseModel):
    amount: int
    by_email: dict[str, int] = {}


def test_a_response_that_does_not_fit_its_model_names_the_fields() -> None:
    """Its rows come from the database: the values, and the keys of a dict, are
    user data, the names of the fields are ours."""
    app = FastAPI()

    @app.get("/rows", response_model=list[Row])
    async def list_rows() -> Any:
        return [{"amount": SECRET, "by_email": {SECRET: SECRET}}] * 50

    with pytest.raises(ResponseValidationError) as caught:
        TestClient(app).get("/rows")
    assert SECRET in str(caught.value)

    assert str(reportable(caught.value)) == (
        "ResponseValidationError in list_rows: response.*.amount: int_parsing; "
        "response.*.by_email.*: int_parsing"
    )


def test_a_scrubbed_error_below_another_keeps_its_summary() -> None:
    error = wrapping(scrub(database_error("22000")))
    error.__context__ = database_error()
    error.__suppress_context__ = False

    assert "ScrubbedError: DBAPIError driver=DriverError sqlstate=22000" in str(
        reportable(error)
    )
