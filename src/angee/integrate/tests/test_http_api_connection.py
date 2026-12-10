"""An HTTP API connection: base URL join, exact host check, credential auth and who may move it."""

from __future__ import annotations

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from rebac import PermissionDenied, system_context

from angee.iam.testing import create_user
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
    # Only a URL that starts with a scheme is absolute; ``://`` further on is part of the path or query.
    assert api.request_url("/go?to=https://evil.example.net/") == "https://api.example.com/v1/go?to=https://evil.example.net/"


def test_a_full_url_needs_https_and_an_allowed_host() -> None:
    api = connection()
    assert api.request_url("https://cdn.example.com/a") == "https://cdn.example.com/a"
    with pytest.raises(ValidationError, match="other.example.net is not allowed"):
        api.request_url("https://other.example.net/x")
    with pytest.raises(ValidationError, match="https"):
        api.request_url("http://api.example.com/x")
    with pytest.raises(ValidationError, match="user name"):
        api.request_url("https://u:p@api.example.com/x")


def test_auth_comes_from_the_credential() -> None:
    assert connection().auth() == ({"Authorization": "Bearer tok"}, [])


def test_a_static_token_goes_in_the_named_header_or_query() -> None:
    api = connection(api_key_header="X-API-Key")
    assert api.auth() == ({"X-API-Key": "tok"}, [])
    api.api_key_header, api.api_key_query = "", "api_key"
    assert api.auth() == ({}, [("api_key", "tok")])


def test_no_credential_sends_no_auth() -> None:
    assert connection(token=None).auth() == ({}, [])


def test_only_a_token_oauth_or_basic_credential_is_admitted() -> None:
    api = connection()
    with system_context(reason="test HTTP API connection"):
        ssh = Credential.objects.create_local_credential(
            api.owner, kind=CredentialKind.SSH_KEY, name="Deploy key", material={"private_key": "k"},
        )
        assert api.capability_impl.credential_blocker(api.credential) is None
        assert "static token, OAuth or basic auth" in (api.capability_impl.credential_blocker(ssh) or "")


def test_an_editor_cannot_send_the_credential_to_another_host() -> None:
    """Who may change where requests go follows the credential, not the connection's editor role."""
    api = connection()
    editor = create_user("http-api-editor")
    with system_context(reason="test HTTP API connection"):
        apps.get_model("integrate", "Integration").objects.get(pk=api.pk).grant_record_access("editor", editor)
    edited = HttpApiConnection.objects.with_actor(editor).get(pk=api.pk)
    edited.display_name = "Renamed"
    edited.full_clean()
    for field, value in (("base_url", "https://evil.example.net"), ("allowed_hosts", ["evil.example.net"])):
        moved = HttpApiConnection.objects.with_actor(editor).get(pk=api.pk)
        setattr(moved, field, value)
        with pytest.raises(PermissionDenied, match="write access to that credential"):
            moved.full_clean()
    owned = HttpApiConnection.objects.with_actor(api.owner).get(pk=api.pk)
    owned.base_url = "https://api2.example.com"
    owned.full_clean()


@pytest.mark.parametrize(("fields", "field"), [
    ({"base_url": "http://api.example.com"}, "base_url"),
    ({"allowed_hosts": ["*.example.com"]}, "allowed_hosts"),
    ({"allowed_hosts": "cdn.example.com"}, "allowed_hosts"),
    ({"base_url": "https://u:p@api.example.com"}, "base_url"),
    ({"api_key_header": "X API Key"}, "api_key_header"),
    ({"api_key_header": "X-API-Key", "api_key_query": "api_key"}, "api_key_query"),
])
def test_invalid_settings_are_refused(fields, field) -> None:
    with pytest.raises(ValidationError) as error:
        connection(**fields)
    assert field in error.value.message_dict
