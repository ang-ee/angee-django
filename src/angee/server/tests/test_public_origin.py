"""The serving addon owns the deployment's public origin."""

from __future__ import annotations

import pytest
from django.core import checks
from django.core.checks.registry import registry
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings

from angee import server
from angee.server.apps import ServerConfig
from angee.server.checks import check_public_origin
from angee.server.origins import PublicOriginUnavailable, configured_public_origin


ORIGINS = [
    ("", False, True),
    ("https://app.example.test", False, True),
    ("https://app.example.test:8443/", False, True),
    ("http://localhost:5173", True, True),
    ("http://app.example.test", False, False),
    ("https://*.example.test", False, False),
    ("https://user:secret@app.example.test", False, False),
    ("https://app.example.test/path", False, False),
    ("https://app.example.test:notaport", False, False),
    ("https://exa mple.test", False, False),
]


@pytest.mark.parametrize(("origin", "debug", "valid"), ORIGINS)
def test_the_configured_public_origin_is_the_one_the_check_accepts_and_none_is_a_coded_refusal(
    origin: str, debug: bool, valid: bool,
) -> None:
    """The accessor asks the owner's rule of the setting: a valid origin comes back bare; an unset or invalid one is
    refused with the owner's code, as an ``ImproperlyConfigured`` too."""

    with override_settings(ANGEE_PUBLIC_ORIGIN=origin, DEBUG=debug):
        if origin and valid:
            assert configured_public_origin() == origin.rstrip("/")
            return
        with pytest.raises(PublicOriginUnavailable) as refusal:
            configured_public_origin()
    assert (refusal.value.code, str(refusal.value)) == ("PUBLIC_ORIGIN_UNAVAILABLE", "PUBLIC_ORIGIN_UNAVAILABLE")
    assert isinstance(refusal.value, ImproperlyConfigured)


@pytest.mark.parametrize(("origin", "debug", "valid"), ORIGINS)
def test_an_invalid_public_origin_fails_the_system_check(origin: str, debug: bool, valid: bool) -> None:
    """Only a bare public origin is trusted for CSRF and links; any other set value is reported."""

    with override_settings(ANGEE_PUBLIC_ORIGIN=origin, DEBUG=debug):
        errors = check_public_origin()
    assert [error.id for error in errors] == ([] if valid else ["angee.E051"])


def test_server_registers_public_origin_as_a_security_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """ServerConfig wires the origin check into Django's security checks."""

    monkeypatch.setattr(registry, "registered_checks", set())
    ServerConfig("angee.server", server).ready()
    assert sum(check is check_public_origin for check in registry.registered_checks) == 1
    assert checks.Tags.security in check_public_origin.tags
