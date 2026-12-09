"""An HTTP API connection: base URL join, exact host check, credential auth headers."""

from __future__ import annotations

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from rebac import system_context

from angee.integrate.credentials import CredentialKind

Credential = apps.get_model("integrate", "Credential")
HttpApiConnection = apps.get_model("integrate", "HttpApiConnection")
Vendor = apps.get_model("integrate", "Vendor")

pytestmark = pytest.mark.django_db


def connection(*, token: str | None = "tok", **fields):
    with system_context(reason="test HTTP API connection"):
        owner = get_user_model().objects.create_user(username="http-api-owner")
        Vendor.objects.get_or_create(slug="http_api", defaults={"display_name": "HTTP API"})
        credential = None if token is None else Credential.objects.create_local_credential(
            owner, kind=CredentialKind.STATIC_TOKEN, name="API key", material={"api_key": token},
        )
        return HttpApiConnection.objects.create_capability(
            owner=owner, credential=credential, display_name="Example API",
            **{"base_url": "https://api.example.com/v1", "allowed_hosts": ["cdn.example.com"], **fields},
        )


def test_the_vendor_comes_from_the_implementation() -> None:
    assert connection().vendor.slug == "http_api"


def test_a_path_joins_the_base_url_and_cannot_change_its_host() -> None:
    api = connection()
    assert api.request_url("/items?q=1") == "https://api.example.com/v1/items?q=1"
    assert api.request_url("//evil.example.net/x") == "https://api.example.com/v1/evil.example.net/x"
    assert api.request_url("") == "https://api.example.com/v1"


def test_a_full_url_needs_https_and_an_allowed_host() -> None:
    api = connection()
    assert api.request_url("https://cdn.example.com/a") == "https://cdn.example.com/a"
    with pytest.raises(ValidationError, match="other.example.net is not allowed"):
        api.request_url("https://other.example.net/x")
    with pytest.raises(ValidationError, match="https"):
        api.request_url("http://api.example.com/x")
    with pytest.raises(ValidationError, match="user name"):
        api.request_url("https://u:p@api.example.com/x")


def test_auth_headers_come_from_the_credential() -> None:
    assert connection().auth_headers() == {"Authorization": "Bearer tok"}


def test_no_credential_sends_no_auth() -> None:
    assert connection(token=None).auth_headers() == {}


@pytest.mark.parametrize(("fields", "field"), [
    ({"base_url": "http://api.example.com"}, "base_url"),
    ({"allowed_hosts": ["*.example.com"]}, "allowed_hosts"),
    ({"allowed_hosts": "cdn.example.com"}, "allowed_hosts"),
])
def test_invalid_settings_are_refused(fields, field) -> None:
    with pytest.raises(ValidationError) as error:
        connection(**fields)
    assert field in error.value.message_dict
