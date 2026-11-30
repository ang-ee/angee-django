"""Native mailer settings and emitted MIME tree fixtures."""

from typing import Any

import pytest
from django.apps import apps
from rebac import system_context

from angee.base.signals import mute_changes

MAILERS = {
    "default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"},
    "transport": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"},
    "smtp": {"BACKEND": "django.core.mail.backends.smtp.EmailBackend", "OPTIONS": {"host": "localhost"}},
}
"""The test mailer is the transport and delivers; the SMTP one is only asked for the envelope it would send."""
NO_TRANSPORT = {"default": MAILERS["default"]}
"""Delivery not configured: no transport mailer is stated."""


@pytest.fixture
def part_tree(db: None) -> tuple[Any, dict[str, Any]]:
    """Persist mixed, alternative, related and forwarded MIME branches."""

    del db
    handle_model = apps.get_model("parties", "Handle")
    message_model = apps.get_model("messaging", "Message")
    part_model = apps.get_model("messaging", "Part")
    fragment_model = apps.get_model("messaging", "Fragment")
    with system_context(reason="messaging part tree setup"), mute_changes():
        message = message_model.objects.create(platform=handle_model.Platform.EMAIL)
        parts: dict[str, Any] = {}
        for name, parent, position, media, text in (
            ("mixed", None, 0, "multipart/mixed", None),
            ("alternative", "mixed", 0, "multipart/alternative", None),
            ("plain", "alternative", 0, "text/plain", "Plain body"),
            ("related", "alternative", 1, "multipart/related", None),
            ("html", "related", 0, "text/html", "<p>HTML body</p>"),
            ("image", "related", 1, "image/png", None),
            ("forwarded", "alternative", 2, "message/rfc822", None),
            ("forwarded_plain", "forwarded", 0, "text/plain", "Forwarded body"),
            ("empty_plain", "mixed", 1, "text/plain", "  "),
            ("attachment", "mixed", 2, "application/pdf", None),
            ("delivery", None, 1, "message/delivery-status", None),
            ("header", "delivery", 0, "text/plain", "Delivery detail"),
        ):
            parts[name] = part_model.objects.create(
                message=message,
                parent=parts[parent] if parent is not None else None,
                position=position,
                type=media,
                role=part_model.PartRole.HEADER if name == "header" else part_model.PartRole.BODY,
                disposition=(
                    part_model.Disposition.ATTACHMENT if name == "attachment" else part_model.Disposition.INLINE
                ),
                fragment=fragment_model.objects.upsert(text=text) if text is not None else None,
            )
    return message, parts
