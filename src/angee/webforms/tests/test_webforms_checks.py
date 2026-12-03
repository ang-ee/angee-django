"""Webforms registers its hook checks when Django installs the addon."""

from django.core.checks.registry import registry

from angee.webforms.apps import check_settings


def test_webforms_registers_its_settings_check() -> None:
    assert check_settings in registry.registered_checks
    assert check_settings() == []
