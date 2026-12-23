"""Integrate-owned model fields: an OAuth client's identifier and secret.

RFC 6749 Appendix A defines both as ``*VSCHAR`` (``%x20-7E``): printable
ASCII and the space, nothing else. A value pasted from a console often brings
more (a list bullet, a non-breaking or zero-width space, a line break), and a
provider refuses the client it reaches with ``invalid_client``.
:func:`client_credential_problem` is the one rule. These fields write a value
without the whitespace around it and refuse a written value the rule refuses,
on ``full_clean`` and on every write that reaches the database (a save, an
insert, ``QuerySet.update``); an expression is refused, since the database
would compute it past the rule. A value a stored row already holds is not
judged again by a write that leaves it as it is (``HeldValueMixin``, the
mechanism implementation selectors share): a row written before the rule saves
its other fields, and ``OAuthClient.client_credential_problem`` reports it.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from typing import Any, ClassVar

from django.core.exceptions import FieldError, ValidationError
from django.db import models
from django.db.models.expressions import Col
from django.utils.deconstruct import deconstructible

from angee.base.fields.encrypted import EncryptedField
from angee.base.fields.held import HeldValueMixin, LoadedValues
from angee.graphql.field_types import register_field_type


def _describe(character: str) -> str:
    """Name one character by its code point, and its Unicode name when it has one."""

    name = unicodedata.name(character, "")
    return f"U+{ord(character):04X} {name}".rstrip()


def client_credential_problem(label: str, value: str) -> str | None:
    """Return why ``value`` cannot be an OAuth client's ``label`` (``client ID`` or ``client secret``); else ``None``.

    The rule is RFC 6749's ``VSCHAR``, and a value with whitespace around it
    (written before the rule) cannot authenticate either. The answer names the
    character and its position and never quotes the value.
    """

    if value != value.strip():
        return f"The {label} has spaces or line breaks around it: re-enter it exactly as the provider shows it."
    for position, character in enumerate(value, start=1):
        if not " " <= character <= "~":
            return (
                f"The {label} holds {_describe(character)} at position {position}. "
                f"An OAuth {label} holds only printable ASCII characters (RFC 6749): "
                "re-enter it exactly as the provider shows it."
            )
    return None


@deconstructible
class ClientCredentialValidator:
    """Django's validator for one OAuth client credential column: :func:`client_credential_problem`."""

    def __init__(self, label: str) -> None:
        self.label = label

    def __call__(self, value: Any) -> None:
        if isinstance(value, str) and (problem := client_credential_problem(self.label, value)) is not None:
            raise ValidationError(problem, code="client_credential")

    def __eq__(self, other: object) -> bool:
        return isinstance(other, ClientCredentialValidator) and other.label == self.label

    def __hash__(self) -> int:
        return hash((type(self), self.label))


class OAuthClientCredentialMixin(HeldValueMixin, models.Field):
    """The write contract of an OAuth client credential column, over the concrete field it narrows.

    :meth:`to_python` strips for ``full_clean`` and :meth:`pre_save` for a save;
    ``default_validators`` (:class:`ClientCredentialValidator`) judge the value,
    and :meth:`get_db_prep_save` runs them on every write that reaches the
    database. A stored row that holds a value the rule refuses keeps it through
    a ``full_clean`` and a save that leave it unchanged (``HeldValueMixin``,
    :meth:`refuses`). An update that leaves the value the row was loaded with
    writes the column as itself: nothing is judged again or re-encrypted, so a
    settings sync without a secret writes none. Migrations record the narrowed
    field (:meth:`deconstruct`), so the rule adds no schema change.
    """

    credential_label: ClassVar[str]
    """How the rule names the value: ``client ID`` or ``client secret``."""
    migration_path: ClassVar[str]
    """The narrowed field's import path, which migrations record."""

    def refuses(self, value: Any) -> bool:
        """Whether :func:`client_credential_problem` refuses ``value``."""

        return isinstance(value, str) and client_credential_problem(self.credential_label, value) is not None

    def to_python(self, value: Any) -> Any:
        """Return the value without the whitespace a paste brings around it."""

        value = super().to_python(value)
        return value.strip() if isinstance(value, str) else value

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        """Write the stripped value; on an update leaving the loaded or a held value, the column as itself."""

        value = super().pre_save(model_instance, add)
        if not isinstance(value, str):
            return value
        if not add and isinstance(model_instance, LoadedValues) and model_instance.loaded_value(self) == value:
            return models.F(self.attname)
        value = value.strip()
        setattr(model_instance, self.attname, value)
        return value

    def get_db_prep_save(self, value: Any, connection: Any) -> Any:
        """Refuse a written value the rule refuses, and any expression but the column written as itself.

        A history copy (``HeldValueMixin.checks_writes`` off) records the value its row stored.
        """

        if isinstance(value, Col) and value.target is self:
            return value
        if hasattr(value, "as_sql") or hasattr(value, "resolve_expression"):
            raise FieldError(
                f"{self.name} stores an OAuth {self.credential_label} written as text, which it checks; it refuses "
                "an expression (F(), Value(), a function or bulk_update()), whose result reaches the database "
                "unchecked."
            )
        if isinstance(value, str):
            value = value.strip()
        if isinstance(value, str) and self.checks_writes:
            try:
                self.run_validators(value)
            except ValidationError as error:
                raise ValidationError({self.name: error.messages}) from None
        return super().get_db_prep_save(value, connection)

    def deconstruct(self) -> tuple[str, str, Sequence[Any], dict[str, Any]]:
        """Record the narrowed field, so the credential rule needs no migration."""

        name, _path, args, kwargs = super().deconstruct()
        return name, self.migration_path, args, kwargs


class OAuthClientIdField(OAuthClientCredentialMixin, models.CharField):
    """An OAuth client identifier: public, a ``VSCHAR`` string (:class:`OAuthClientCredentialMixin`)."""

    credential_label = "client ID"
    default_validators = [ClientCredentialValidator(credential_label)]
    migration_path = "django.db.models.CharField"


class OAuthClientSecretField(OAuthClientCredentialMixin, EncryptedField):
    """An OAuth client secret: encrypted at rest, a ``VSCHAR`` string (:class:`OAuthClientCredentialMixin`).

    Other secrets keep :class:`~angee.base.fields.encrypted.EncryptedField`'s
    any-text contract; a password may hold any character.
    """

    credential_label = "client secret"
    default_validators = [ClientCredentialValidator(credential_label)]
    migration_path = "angee.base.fields.encrypted.EncryptedField"


register_field_type(OAuthClientIdField, str)
