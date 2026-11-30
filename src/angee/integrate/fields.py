"""Integrate-owned model fields: an OAuth client's identifier and secret.

RFC 6749 Appendix A defines both as ``*VSCHAR`` (``%x20-7E``): printable
ASCII and the space, nothing else. A value pasted from a console often brings
more (a list bullet, a non-breaking or zero-width space, a line break), and a
provider refuses the client it reaches with ``invalid_client``. These fields
store the value without the whitespace around it and refuse anything else
outside that range on every write, so the console, the settings sync, the
resource loader and GraphQL all meet the one rule.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from typing import Any, ClassVar

from django.core.exceptions import ValidationError
from django.db import models

from angee.base.fields.encrypted import EncryptedField
from angee.graphql.field_types import register_field_type


def _describe(character: str) -> str:
    """Name one character by its code point, and its Unicode name when it has one."""

    name = unicodedata.name(character, "")
    return f"U+{ord(character):04X} {name}".rstrip()


class OAuthClientCredentialField(models.Field):
    """An OAuth client credential column: stripped, then refused unless every character is ``VSCHAR``.

    A mixin over the concrete field it narrows. :meth:`credential_problem` is
    the rule; :meth:`to_python` strips for ``full_clean``, :meth:`pre_save`
    for every save, and :meth:`get_db_prep_save` refuses on every write that
    reaches the database, so an ``update()`` meets it too. The refusal names the
    character and its position and never quotes the value. Migrations record the
    narrowed field (:meth:`deconstruct`), so the rule adds no schema change.
    """

    credential_label: ClassVar[str]
    """How the refusal names the value: ``client ID`` or ``client secret``."""
    migration_path: ClassVar[str]
    """The narrowed field's import path, which migrations record."""

    @classmethod
    def credential_problem(cls, value: str) -> str | None:
        """Return why ``value`` cannot be this client credential, without quoting it; ``None`` when it can."""

        for position, character in enumerate(value, start=1):
            if not " " <= character <= "~":
                return (
                    f"The {cls.credential_label} holds {_describe(character)} at position {position}. "
                    f"An OAuth {cls.credential_label} holds only printable ASCII characters (RFC 6749): "
                    "re-enter it exactly as the provider shows it."
                )
        return None

    def to_python(self, value: Any) -> Any:
        """Return the value without the whitespace a paste brings around it."""

        value = super().to_python(value)
        return value.strip() if isinstance(value, str) else value

    def validate(self, value: Any, model_instance: models.Model | None) -> None:
        """Refuse a value that is no client credential, after Django's own field validation."""

        super().validate(value, model_instance)
        if isinstance(value, str) and (problem := self.credential_problem(value)) is not None:
            raise ValidationError(problem, code="client_credential")

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        """Store the stripped value on the instance it saves."""

        value = super().pre_save(model_instance, add)
        if isinstance(value, str):
            value = value.strip()
            setattr(model_instance, self.attname, value)
        return value

    def get_db_prep_save(self, value: Any, connection: Any) -> Any:
        """Refuse a value that is no client credential, whichever write reaches the database."""

        if isinstance(value, str):
            value = value.strip()
            if (problem := self.credential_problem(value)) is not None:
                raise ValidationError({self.name: [problem]})
        return super().get_db_prep_save(value, connection)

    def deconstruct(self) -> tuple[str, str, Sequence[Any], dict[str, Any]]:
        """Record the narrowed field, so the credential rule needs no migration."""

        name, _path, args, kwargs = super().deconstruct()
        return name, self.migration_path, args, kwargs


class OAuthClientIdField(OAuthClientCredentialField, models.CharField):
    """An OAuth client identifier: public, a ``VSCHAR`` string (:class:`OAuthClientCredentialField`)."""

    credential_label = "client ID"
    migration_path = "django.db.models.CharField"


class OAuthClientSecretField(OAuthClientCredentialField, EncryptedField):
    """An OAuth client secret: encrypted at rest, a ``VSCHAR`` string (:class:`OAuthClientCredentialField`).

    Other secrets keep :class:`~angee.base.fields.encrypted.EncryptedField`'s
    any-text contract; a password may hold any character.
    """

    credential_label = "client secret"
    migration_path = "angee.base.fields.encrypted.EncryptedField"


def client_credentials_problem(client_id: str, client_secret: str = "") -> str | None:
    """Return why ``client_id`` or ``client_secret`` cannot authenticate a client, the ID first; ``None`` when both can.

    The columns' rule applied to values already read, for a row written before
    it (``OAuthClient.client_credential_problem``) and a request about to send
    them (``OAuthClientProtocol``).
    """

    return OAuthClientIdField.credential_problem(client_id) or OAuthClientSecretField.credential_problem(client_secret)


register_field_type(OAuthClientIdField, str)
