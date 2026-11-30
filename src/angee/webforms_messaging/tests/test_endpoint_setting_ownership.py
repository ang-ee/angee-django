"""Endpoint settings ownership across forms and messaging."""

from django.conf import settings

from angee.messaging import autoconfig as messaging
from angee.webforms import autoconfig as webforms

BOUNDS = {
    "ANGEE_WEBFORM_MAX_BODY_BYTES": 65_536,
    "ANGEE_WEBFORM_RATE_LIMIT_BURST": 10,
    "ANGEE_WEBFORM_RATE_LIMIT_WINDOW": 60,
    "ANGEE_WEBFORM_HONEYPOT_FIELD": "_website",
    "ANGEE_WEBFORM_TOKEN_HOOK": "",
}


def test_each_bound_of_the_endpoint_is_declared_by_exactly_one_addon() -> None:
    """The addon whose address reads a bound declares it; messaging, which has no form address, declares none."""

    assert {name: value for name, value in webforms.SETTINGS.items() if name in BOUNDS} == BOUNDS
    assert not BOUNDS.keys() & messaging.SETTINGS.keys()
    assert {name: getattr(settings, name) for name in BOUNDS} == BOUNDS
