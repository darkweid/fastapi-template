from typing import Any

from markupsafe import Markup
import pytest

from src.core.email_service.schemas import MailTemplateNotificationBody
from src.core.email_service.smtp_mailer import (
    TEMPLATES_DIRECTORY,
    build_template_environment,
)

ACCOUNT = {"title": "Title", "name": "Ada", "link": "https://example.com/?token=abc"}
BODIES = [
    pytest.param("verification.html", ACCOUNT, id="verification"),
    pytest.param("reset_password.html", ACCOUNT, id="reset-password"),
    pytest.param(
        "user_request_notification.html",
        {**ACCOUNT, "is_approved": True},
        id="request-approved",
    ),
    pytest.param(
        "user_request_notification.html",
        {**ACCOUNT, "is_approved": False, "reason": "Incomplete"},
        id="request-denied",
    ),
    pytest.param(
        "notification.html", {"title": "Title", "message": "One\nTwo"}, id="plain"
    ),
    pytest.param(
        "notification.html",
        {"title": "Title", "message": Markup("<b>One</b>\nTwo")},  # noqa: S704
        id="markup",
    ),
]


def render(template_name: str, **context: Any) -> str:
    return build_template_environment().get_template(template_name).render(**context)


def test_every_template_is_covered() -> None:
    covered = {body.values[0] for body in BODIES}

    assert covered == {path.name for path in TEMPLATES_DIRECTORY.glob("*.html")} - {
        "base.html"
    }


@pytest.mark.parametrize(("template_name", "body"), BODIES)
def test_a_line_break_is_rendered_and_never_shown(
    template_name: str, body: dict[str, Any]
) -> None:
    html = render(template_name, **body)

    assert "<br>" in html
    assert "&lt;" not in html
    assert "TemplateReference" not in html


@pytest.mark.parametrize(("template_name", "body"), BODIES)
def test_a_mail_loads_nothing_it_was_not_given(
    template_name: str, body: dict[str, Any]
) -> None:
    """An empty `src` shows as a broken image, and a font host learns who opened
    the mail."""
    html = render(template_name, **body)

    assert "<img" not in html
    assert "fonts.googleapis.com" not in html


def test_a_message_from_a_user_is_shown_as_text() -> None:
    html = render(
        "notification.html",
        title="Title",
        message='<script>alert(1)</script>\n<a href="https://evil.example">Pay</a>',
    )

    assert "<script>" not in html
    assert '<a href="https://evil.example">' not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;<br>&lt;a" in html


@pytest.mark.parametrize(
    "template_name", ["verification.html", "user_request_notification.html"]
)
def test_a_name_inside_a_template_message_is_escaped(template_name: str) -> None:
    html = render(
        template_name, title="Title", name="<i>Ada</i>", link="", is_approved=True
    )

    assert "&lt;i&gt;Ada&lt;/i&gt;" in html
    assert "<i>" not in html


@pytest.mark.parametrize("is_approved", [True, False])
@pytest.mark.parametrize("template_name", sorted({body.values[0] for body in BODIES}))
def test_no_field_of_any_template_reaches_the_mail_as_markup(
    template_name: str, is_approved: bool
) -> None:
    hostile = '"><script>x</script>'
    fields = ("title", "name", "link", "message", "reason", "logo_url", "year")

    html = render(
        template_name, **dict.fromkeys(fields, hostile), is_approved=is_approved
    )

    assert "&lt;script&gt;" in html
    assert "<script>" not in html


def test_the_notification_body_fills_its_template() -> None:
    body = MailTemplateNotificationBody(title="Title", message="Disk is full")

    html = render("notification.html", **body.model_dump())

    assert "Disk is full" in html
