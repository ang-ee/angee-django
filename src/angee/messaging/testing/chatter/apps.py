"""AppConfig for the record-chatter REBAC demo (test-only installed app).

The native addon hosts compose this test-only Django app alongside Messaging.
REBAC discovers its adjacent schema and additive permission declarations.
"""

from __future__ import annotations

from django.apps import AppConfig


class ChatterDemoConfig(AppConfig):
    """Installed app hosting the gated threaded record used by the messaging tests."""

    name = "angee.messaging.testing.chatter"
    label = "chatterdemo"
    default_auto_field = "django.db.models.BigAutoField"
