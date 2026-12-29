from email.message import EmailMessage
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from aiosmtplib import SMTPResponse
import pytest

from src.core.email_service import smtp_mailer as smtp_mailer_module
from src.core.email_service.enums import MessageType
from src.core.email_service.schemas import MailTemplateVerificationBody
from src.core.email_service.smtp_mailer import SmtpMailer
from src.core.utils.datetime_utils import get_utc_now
from src.main.config import BroadcastingConfig
from tests.helpers.logs import capture_logger
from tests.helpers.providers import ProvideValue


def build_config(**overrides: Any) -> BroadcastingConfig:
    values = {
        "EMAIL_SERVER": "smtp.example.com",
        "EMAIL_PORT": 587,
        "EMAIL_PASSWORD": "secret",
        "EMAIL_USER": "sender@example.com",
        "EMAIL_FROM_NAME": "Example App",
        "EMAIL_USE_TLS": False,
        "EMAIL_STARTTLS": True,
        "VALIDATE_CERTS": False,
    }
    values.update(overrides)
    return BroadcastingConfig(**values)


@pytest.fixture
def send_mock(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value=({}, "OK"))
    monkeypatch.setattr(smtp_mailer_module.aiosmtplib, "send", mock)
    return mock


def sent_message(send_mock: AsyncMock) -> EmailMessage:
    return send_mock.await_args.args[0]


@pytest.mark.asyncio
async def test_send_template_renders_body_and_headers(send_mock: AsyncMock) -> None:
    mailer = SmtpMailer(build_config())

    await mailer.send_template(
        subject="Verification Message",
        recipients=["first@example.com", "second@example.com"],
        template_name="notification.html",
        template_data={"title": "Notification", "message": "Hello"},
    )

    message = sent_message(send_mock)
    assert message["Subject"] == "Verification Message"
    assert message["From"] == "Example App <sender@example.com>"
    assert message["To"] == "first@example.com, second@example.com"
    assert message["Message-ID"]
    assert message.get_content_type() == "text/html"
    assert "Notification" in message.get_content()


@pytest.mark.asyncio
async def test_send_template_accepts_pydantic_body(send_mock: AsyncMock) -> None:
    mailer = SmtpMailer(build_config())

    await mailer.send_template(
        subject="Verification Message",
        recipients=["first@example.com"],
        template_name="verification.html",
        template_data=MailTemplateVerificationBody(
            title="Verification Message",
            link="https://example.com/verify?token=abc",
            name="Ada",
        ),
    )

    body = sent_message(send_mock).get_content()
    assert "Ada" in body
    assert "https://example.com/verify?token=abc" in body


@pytest.mark.parametrize(
    ("from_address", "sender"),
    [("hello@example.org", "hello@example.org"), ("", "sender@example.com")],
)
async def test_the_sender_is_its_own_setting_or_the_smtp_login(
    from_address: str, sender: str, send_mock: AsyncMock
) -> None:
    """The login of SendGrid or SES is no address at all."""
    mailer = SmtpMailer(build_config(EMAIL_FROM_ADDRESS=from_address))

    await mailer.send_with_attachments("Report", ["first@example.com"], "Body", [])

    assert sent_message(send_mock)["From"] == f"Example App <{sender}>"
    assert send_mock.await_args.kwargs["username"] == "sender@example.com"


async def test_send_template_supplies_the_year_and_the_logo(
    send_mock: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = get_utc_now().replace(year=2031)
    monkeypatch.setattr(smtp_mailer_module, "get_utc_now", ProvideValue(now))
    logo_url = "https://cdn.example.com/logo.png"
    mailer = SmtpMailer(build_config(EMAIL_LOGO_URL=logo_url))

    await mailer.send_template(
        subject="Notification",
        recipients=["first@example.com"],
        template_name="notification.html",
        template_data={"title": "Notification", "message": "Hello"},
    )

    body = sent_message(send_mock).get_content()
    assert "Copyright © 2031 App Name" in body
    assert f'src="{logo_url}"' in body


@pytest.mark.asyncio
async def test_send_template_honours_plain_subtype(send_mock: AsyncMock) -> None:
    mailer = SmtpMailer(build_config())

    await mailer.send_template(
        subject="Plain",
        recipients=["first@example.com"],
        template_name="notification.html",
        template_data={"title": "Notification", "message": "Hello"},
        subtype=MessageType.PLAIN,
    )

    assert sent_message(send_mock).get_content_type() == "text/plain"


@pytest.mark.asyncio
async def test_send_with_attachments_encodes_every_file(
    send_mock: AsyncMock, tmp_path: Path
) -> None:
    text_file = tmp_path / "report.txt"
    text_file.write_text("report body")
    binary_file = tmp_path / "logo.png"
    binary_file.write_bytes(b"\x89PNG\r\n")
    mailer = SmtpMailer(build_config())

    await mailer.send_with_attachments(
        subject="Report",
        recipients=["first@example.com"],
        body_text="See attached",
        file_paths=[text_file, binary_file],
    )

    attachments = list(sent_message(send_mock).iter_attachments())
    assert [part.get_filename() for part in attachments] == ["report.txt", "logo.png"]
    assert attachments[0].get_content_type() == "text/plain"
    assert attachments[1].get_content_type() == "image/png"
    assert attachments[1].get_payload(decode=True) == b"\x89PNG\r\n"


@pytest.mark.asyncio
async def test_send_with_attachment_bytes_encodes_every_attachment(
    send_mock: AsyncMock,
) -> None:
    mailer = SmtpMailer(build_config())

    await mailer.send_with_attachment_bytes(
        subject="Report",
        recipients=["first@example.com"],
        body_text="See attached",
        attachments=[
            ("report.txt", b"report body"),
            ("logo.png", b"\x89PNG\r\n"),
        ],
    )

    attachments = list(sent_message(send_mock).iter_attachments())
    assert [part.get_filename() for part in attachments] == ["report.txt", "logo.png"]
    assert attachments[0].get_content_type() == "text/plain"
    assert attachments[1].get_content_type() == "image/png"
    assert attachments[1].get_payload(decode=True) == b"\x89PNG\r\n"


@pytest.mark.asyncio
async def test_send_passes_transport_settings(send_mock: AsyncMock) -> None:
    mailer = SmtpMailer(build_config(EMAIL_USE_TLS=True, EMAIL_STARTTLS=False))

    await mailer.send_with_attachments(
        subject="Report",
        recipients=["first@example.com"],
        body_text="See attached",
        file_paths=[],
    )

    kwargs = send_mock.await_args.kwargs
    assert kwargs["hostname"] == "smtp.example.com"
    assert kwargs["port"] == 587
    assert kwargs["use_tls"] is True
    assert kwargs["start_tls"] is False
    assert kwargs["validate_certs"] is False
    assert kwargs["username"] == "sender@example.com"
    assert kwargs["password"] == "secret"


@pytest.mark.asyncio
async def test_send_skips_authentication_without_password(
    send_mock: AsyncMock,
) -> None:
    mailer = SmtpMailer(build_config(EMAIL_PASSWORD=""))

    await mailer.send_with_attachments(
        subject="Report",
        recipients=["first@example.com"],
        body_text="See attached",
        file_paths=[],
    )

    kwargs = send_mock.await_args.kwargs
    assert kwargs["username"] is None
    assert kwargs["password"] is None


@pytest.fixture
def capture_message(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    mock = MagicMock()
    monkeypatch.setattr("sentry_sdk.capture_message", mock)
    return mock


async def test_a_partly_refused_mail_is_reported_and_not_raised(
    send_mock: AsyncMock,
    capture_message: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """aiosmtplib raises only when every recipient is refused. Raising here would
    send the mail again to those who have it."""
    refused = "gone@example.com"
    send_mock.return_value = (
        {refused: SMTPResponse(550, f"{refused} unknown")},
        "OK",
    )
    mailer = SmtpMailer(build_config())

    with capture_logger(caplog, smtp_mailer_module.logger):
        await mailer.send_with_attachments(
            "Report", ["first@example.com", refused], "Body", []
        )

    assert "refused 1 of 2 recipients" in caplog.text
    assert "accepted 1 of 2 recipients" in caplog.text
    capture_message.assert_called_once()
    for text in (caplog.text, str(capture_message.call_args)):
        assert "550" in text
        assert "example.com" not in text


async def test_a_mail_everyone_accepted_reports_nothing(
    send_mock: AsyncMock, capture_message: MagicMock
) -> None:
    await SmtpMailer(build_config()).send_with_attachments(
        "Report", ["first@example.com"], "Body", []
    )

    capture_message.assert_not_called()
