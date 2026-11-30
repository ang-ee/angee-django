"""AppConfig for the additive Zed extension contributor used by shared tests.

The example exercises record, decision and binding access through
``permissions.extends.zed``; the composer merges its fragments into their owners.
"""

from django.apps import AppConfig


class ExtContribConfig(AppConfig):
    """Example demonstrating additive grants from external record owners."""

    name = "tests.extcontrib"
    label = "extcontrib"
    default_auto_field = "django.db.models.BigAutoField"
