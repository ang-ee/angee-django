"""An OAuth client's identifier and secret are RFC 6749 ``VSCHAR`` strings on every write path.

A value pasted from a console brings its surroundings: a list bullet, a non-breaking
or zero-width space, a line break. The columns store a value without the whitespace
around it and refuse any other character outside printable ASCII, naming the
character and where it is, never the value (``OAuthClientCredentialField``). A row
written before the rule never reaches the provider: its secret is refused where a
flow starts and before any token request. Every secret here is synthetic.
"""

from __future__ import annotations

from typing import Any

import httpx2
import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from rebac import system_context

from angee.graphql.testing.documents import execute_schema
from angee.graphql.testing.documents import result_data as _data
from angee.integrate.credentials import CredentialKind
from angee.integrate.oauth.client import OAuthClientProtocol
from angee.integrate.oauth.errors import CLIENT_NOT_CONFIGURED, OAuthFlowError
from angee.integrate.testing.http import mock_transport
from tests.conftest import Credential, OAuthClient, create_user
from tests.test_integrate_graphql import _platform_admin, _schema

pytestmark = pytest.mark.django_db

_CREDENTIALS = ("client_id", "client_secret")
_ENDPOINTS = {"authorize_endpoint": "https://provider.example/auth", "token_endpoint": "https://provider.example/token"}

_PASTES = [
    pytest.param("\u2022 synthetic-secret", "U+2022 BULLET at position 1", id="bullet"),
    pytest.param("synthetic\u00a0secret", "U+00A0 NO-BREAK SPACE at position 10", id="no-break-space"),
    pytest.param("synthetic\u200bsecret", "U+200B ZERO WIDTH SPACE at position 10", id="zero-width-space"),
    pytest.param("synthetic\nsecret", "U+000A at position 10", id="line-break"),
]


def _client(slug: str, **fields: Any) -> Any:
    with system_context(reason="tests.oauth_client_credentials.create"):
        return OAuthClient.objects.create(
            slug=slug, display_name=slug.title(), **{"client_id": "cid", **_ENDPOINTS, **fields},
        )


def _store_raw(client: Any, **values: str) -> None:
    """Write a value as a row from before the rule holds it, past the field's own refusal."""

    columns = []
    for name, value in values.items():
        field = client._meta.get_field(name)
        stored = field._fernet().encrypt(value.encode()).decode() if name == "client_secret" else value
        columns.append((connection.ops.quote_name(field.column), stored))
    with connection.cursor() as cursor:
        cursor.execute(
            f"UPDATE {connection.ops.quote_name(client._meta.db_table)} SET "
            + ", ".join(f"{column} = %s" for column, _ in columns)
            + " WHERE id = %s",
            [*(stored for _, stored in columns), client.pk],
        )


@pytest.mark.parametrize(("pasted", "named"), _PASTES)
def test_a_secret_outside_vschar_is_refused_on_save_clean_and_update_naming_the_character_never_the_value(
    pasted: str, named: str,
) -> None:
    with pytest.raises(ValidationError) as on_save:
        _client("refused-on-save", client_secret=pasted)
    [message] = on_save.value.message_dict["client_secret"]
    assert named in message
    assert "re-enter it exactly" in message
    assert "synthetic" not in message

    unsaved = OAuthClient(slug="refused-on-clean", display_name="Refused", client_id="cid", client_secret=pasted)
    with system_context(reason="tests.oauth_client_credentials.clean"), pytest.raises(ValidationError) as on_clean:
        unsaved.full_clean()
    assert any(named in text for text in on_clean.value.message_dict["client_secret"])

    client = _client("refused-on-update")
    with system_context(reason="tests.oauth_client_credentials.update"), pytest.raises(ValidationError):
        OAuthClient.objects.filter(pk=client.pk).update(client_secret=pasted)
    with system_context(reason="tests.oauth_client_credentials.verify"):
        assert OAuthClient.objects.get(pk=client.pk).client_secret == ""
        assert not OAuthClient.objects.filter(slug="refused-on-save").exists()


def test_a_client_id_outside_vschar_is_refused_too() -> None:
    with pytest.raises(ValidationError) as refused:
        _client("refused-id", client_id="cid\u200b.apps.example")
    [message] = refused.value.message_dict["client_id"]
    assert "The client ID holds U+200B ZERO WIDTH SPACE at position 4" in message


def test_surrounding_whitespace_is_dropped_on_save_and_on_clean() -> None:
    client = _client("stripped", client_id="  cid.apps.example \n", client_secret="\tsynthetic secret value \r\n")
    with system_context(reason="tests.oauth_client_credentials.verify"):
        stored = OAuthClient.objects.get(pk=client.pk)
    # A space inside is VSCHAR and stays; the paste's surroundings go, from the row and the saved instance alike.
    assert (stored.client_id, stored.client_secret) == ("cid.apps.example", "synthetic secret value")
    assert (client.client_id, client.client_secret) == (stored.client_id, stored.client_secret)

    unsaved = OAuthClient(slug="cleaned", display_name="Cleaned", client_id=" cid ", client_secret=" synthetic \n")
    unsaved.clean_fields(exclude=[field.name for field in OAuthClient._meta.fields if field.name not in _CREDENTIALS])
    assert (unsaved.client_id, unsaved.client_secret) == ("cid", "synthetic")


def test_the_settings_sync_stores_a_trailing_line_break_stripped_and_refuses_a_bullet() -> None:
    entry = {"slug": "from-settings", "display_name": "From settings", "client_id": "cid", **_ENDPOINTS}

    (synced,) = OAuthClient.objects.sync_from_settings([{**entry, "client_secret": "synthetic-secret\n"}])
    with system_context(reason="tests.oauth_client_credentials.verify"):
        assert OAuthClient.objects.get(pk=synced.pk).client_secret == "synthetic-secret"

    with pytest.raises(ValidationError, match="U\\+2022 BULLET at position 1"):
        OAuthClient.objects.sync_from_settings([{**entry, "client_secret": "\u2022 synthetic-secret"}])
    with system_context(reason="tests.oauth_client_credentials.verify"):
        assert OAuthClient.objects.get(pk=synced.pk).client_secret == "synthetic-secret"


def test_the_console_write_refuses_a_pasted_bullet_on_its_field() -> None:
    admin = _platform_admin("oauth-credentials-admin")
    client = _client("console-write")
    result = execute_schema(
        _schema(),
        """
        mutation Update($id: String!, $secret: String!) {
          update_oauth_clients_by_pk(pk_columns: {id: $id}, _set: {client_secret: $secret}) { id }
        }
        """,
        {"id": str(client.sqid), "secret": "\u2022 synthetic-secret"},
        user=admin,
    )

    assert result.errors
    errors = result.errors[0].extensions["validationErrors"]["client_secret"]
    assert any("U+2022 BULLET at position 1" in text for text in errors)
    assert not any("synthetic" in text for text in errors)


def test_a_stored_secret_from_before_the_rule_is_refused_before_the_provider_is_asked() -> None:
    """Readiness stays secret-free; a flow start and every token request refuse the secret, without a request."""

    admin = _platform_admin("oauth-credentials-stored-admin")
    client = _client("stored-bullet")
    _store_raw(client, client_secret="\u2022 synthetic-secret")
    with system_context(reason="tests.oauth_client_credentials.stored"):
        stored = OAuthClient.objects.get(pk=client.pk)
        problem = stored.client_credential_problem()
        assert problem is not None and "The client secret holds U+2022 BULLET at position 1" in problem
        assert "synthetic" not in problem
        assert stored.configuration_state == "ready"
        with pytest.raises(OAuthFlowError) as refused:
            stored.require_configured()
        assert (refused.value.code, str(refused.value)) == (CLIENT_NOT_CONFIGURED, problem)
        assert refused.value.public_message == "This connection is not configured."

    with mock_transport(lambda request: httpx2.Response(401, json={"error": "invalid_client"})) as requests:
        with pytest.raises(OAuthFlowError) as on_refresh:
            OAuthClientProtocol(stored).refresh_token(refresh_token="synthetic-refresh")
    assert on_refresh.value.code == CLIENT_NOT_CONFIGURED
    assert requests == []

    listed = _data(execute_schema(
        _schema(),
        "query($id: String!) { oauth_clients_by_pk(id: $id) { configuration_state configuration_problem } }",
        {"id": str(client.sqid)},
        user=admin,
    ))["oauth_clients_by_pk"]
    assert listed == {"configuration_state": "ready", "configuration_problem": problem}


def test_a_stored_client_id_from_before_the_rule_reads_as_needing_its_client() -> None:
    client = _client("stored-id-bullet")
    _store_raw(client, client_id="\u2022cid")
    with system_context(reason="tests.oauth_client_credentials.stored_id"):
        stored = OAuthClient.objects.get(pk=client.pk)
        assert stored.configuration_state == "needs_client"
        assert OAuthClient.objects.enabled_for_slug("stored-id-bullet") is None
        assert "client ID holds U+2022 BULLET at position 1" in str(stored.client_credential_problem())


def test_other_secrets_keep_any_character() -> None:
    """A Basic-auth password may hold a bullet, a non-breaking space or a line break."""

    user = create_user("oauth-credentials-password-owner")
    password = "\u2022 p\u00e4ss\u00a0word\n"
    credential = Credential.objects.create_local_credential(
        user, kind=CredentialKind.BASIC_AUTH, name="Mail login", material={"username": "ada", "password": password},
    )
    with system_context(reason="tests.oauth_client_credentials.password"):
        assert Credential.objects.get(pk=credential.pk).reveal() == {"username": "ada", "password": password}
