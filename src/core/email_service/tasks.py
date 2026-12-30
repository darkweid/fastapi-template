from pathlib import PurePosixPath
import re
from typing import Any

from aiosmtplib import SMTPRecipientsRefused
from jinja2 import TemplateRuntimeError

from loggers import get_logger
from src.core.email_service.enums import MessageType
from src.core.email_service.interfaces import AbstractMailer
from src.core.email_service.smtp_mailer import SmtpMailer
from src.core.errors.describe import describe_error, reportable
from src.core.errors.exceptions import (
    InfrastructureException,
    InstanceNotFoundException,
    PayloadTooLargeException,
)
from src.core.errors.scrubbed import NotRetryableError
from src.core.storage.s3.dependencies import build_s3_adapter
from src.core.utils.security import mask_email
from src.main.config import config
from taskiq_worker.broker import broker

logger = get_logger(__name__)

# Rendering and header building put a template value or an address into the text of
# these, on top of what `reportable` knows.
DELIVERY_ECHOING_ERRORS = (ValueError, KeyError, TemplateRuntimeError)

# 5.1.7 and 5.1.8 refuse the sender's address: our setting, not the recipient.
WRONG_RECIPIENT_STATUS = re.compile(r"5\.1\.(?![78]\b)")

# `max_retries` counts the first run: 8 attempts over about 90 minutes, so a mail
# outlives an outage of the SMTP server.
DELIVERY_RETRY_LABELS: dict[str, Any] = {
    "retry_on_error": True,
    "max_retries": 8,
    "max_retry_delay": 1800,
}


def delivery_failure(error: Exception) -> BaseException:
    """
    What a mail task logs and raises in place of `error`.

    An SMTP error quotes the recipients, and taskiq logs whatever leaves the
    task; an error that echoes nothing is answered as it is.

    Two failures end the retries. A wrong address of every recipient: a quota or a
    blocklist answers 5xx as well and may let the mail through later. An attachment
    too large or missing: the caller uploads before it queues the mail, and S3 shows
    an object as soon as its upload returns. A missing one is retried only when a
    denied read counts as missing too, since a permission can be fixed.
    """
    if isinstance(error, PayloadTooLargeException) or (
        isinstance(error, InstanceNotFoundException)
        and not config.s3.S3_TREAT_ACCESS_DENIED_AS_MISSING
    ):
        return NotRetryableError(describe_error(error)).with_traceback(
            error.__traceback__
        )
    if isinstance(error, SMTPRecipientsRefused) and all(
        refusal.code >= 500 and WRONG_RECIPIENT_STATUS.match(refusal.message)
        for refusal in error.recipients
    ):
        codes = sorted({refusal.code for refusal in error.recipients})
        return NotRetryableError(f"SMTPRecipientsRefused codes={codes}").with_traceback(
            error.__traceback__
        )
    return reportable(error, DELIVERY_ECHOING_ERRORS)


def get_mailer() -> AbstractMailer:
    """Build a mailer from config; tasks construct it per run."""
    return SmtpMailer(config.broadcasting)


@broker.task(task_name="send_email", **DELIVERY_RETRY_LABELS)
async def send_email_task(
    subject: str,
    recipients: list[str],
    template_name: str,
    context: dict[str, Any],
    subtype: str = MessageType.HTML,
) -> None:
    mailer = get_mailer()
    try:
        await mailer.send_template(
            subject=subject,
            recipients=recipients,
            template_data=context,
            template_name=template_name,
            subtype=MessageType(subtype),
        )
        logger.info(
            "Email handed to the SMTP server for %s",
            [mask_email(r) for r in recipients],
        )
    except Exception as error:
        failure = delivery_failure(error)
        logger.error("Failed to send email", exc_info=failure)
        if failure is error:
            raise
        raise failure from None


@broker.task(task_name="send_email_with_s3_attachments", **DELIVERY_RETRY_LABELS)
async def send_email_with_s3_attachments_task(
    subject: str,
    recipients: list[str],
    attachment_keys: list[str],
    subtype: str = MessageType.PLAIN,
    *,
    cleanup: bool = False,
) -> None:
    # Defensive: the outbox row can outlive a config flip, so a task picked up
    # after S3 was disabled must fail loudly rather than crash on a missing adapter.
    if not config.s3.S3_ENABLED:
        raise InfrastructureException(
            "S3 is disabled: set S3_ENABLED=true and provide S3 credentials"
        )

    mailer = get_mailer()
    try:
        async with build_s3_adapter(config.s3) as s3:
            attachments = [
                (
                    PurePosixPath(key).name,
                    await s3.download_bytes(
                        key, max_size_bytes=config.s3.S3_MAX_UPLOAD_SIZE_BYTES
                    ),
                )
                for key in attachment_keys
            ]
            await mailer.send_with_attachment_bytes(
                subject=subject,
                recipients=recipients,
                body_text="",
                attachments=attachments,
                subtype=MessageType(subtype),
            )
            # Deleting only after a confirmed send keeps a failed attempt (or a
            # retry) able to re-download the same keys and try again.
            if cleanup:
                failures: list[Exception] = []
                for key in attachment_keys:
                    # Delivery already succeeded above; a delete failure must never
                    # propagate here, or RetryMiddleware would rerun the whole
                    # task and resend the email that already went out.
                    try:
                        await s3.delete_object(key)
                    except Exception as error:
                        failures.append(error)
                if failures:
                    # Without the keys: one may hold a file name or a user's id.
                    logger.warning(
                        "S3 attachments not deleted after the send: %d of %d, "
                        "last error: %s",
                        len(failures),
                        len(attachment_keys),
                        describe_error(failures[-1]),
                    )
        logger.info(
            "Email with S3 attachments handed to the SMTP server for %s",
            [mask_email(r) for r in recipients],
        )
    except Exception as error:
        failure = delivery_failure(error)
        logger.error("Failed to send email with S3 attachments", exc_info=failure)
        if failure is error:
            raise
        raise failure from None
