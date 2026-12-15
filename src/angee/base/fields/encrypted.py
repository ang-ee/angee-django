"""Secret model text stored as per-column Fernet tokens."""

from __future__ import annotations

from base64 import urlsafe_b64encode
from functools import cached_property
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.core.exceptions import FieldError, ImproperlyConfigured
from django.db import models
from django.db.models.query_utils import DeferredAttribute
from django.utils.encoding import force_bytes


class _UnreadableSecret:
    """Carry a decryption error to the attribute access that needs the secret."""

    def __init__(self, column: str) -> None:
        self.column = column

    def __repr__(self) -> str:
        return f"<InvalidEncryptedValue {self.column}>"

    def error(self) -> ImproperlyConfigured:
        return ImproperlyConfigured(
            f"Cannot decrypt {self.column}: ciphertext is not valid for the current "
            "SECRET_KEY-derived key (rotated SECRET_KEY, renamed model/field label, or non-encrypted data). "
            "Plan key rotation with ANGEE_FERNET_KEYS/MultiFernet before changing SECRET_KEY or model labels."
        )


class _SecretAttribute(DeferredAttribute):
    def __set__(self, instance: models.Model, value: Any) -> None:
        instance.__dict__[self.field.attname] = value

    def __get__(self, instance: models.Model | None, cls: type[models.Model] | None = None) -> Any:
        value = super().__get__(instance, cls)
        if isinstance(value, _UnreadableSecret):
            raise value.error()
        return value


class EncryptedField(models.TextField):
    """Encrypt scalar text with HKDF-SHA256 and Fernet when writing it to Django.

    Tokens depend on SECRET_KEY and the bound model/field label. Rotation or
    renaming requires a data migration. Only null checks are meaningful, and
    ciphertext cannot support value-based uniqueness. Do not publish this field
    through a GraphQL type.
    """

    descriptor_class = _SecretAttribute
    _column: str | None = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if kwargs.get("unique") or kwargs.get("primary_key"):
            raise ImproperlyConfigured(
                "EncryptedField cannot be unique or a primary key: "
                "non-deterministic ciphertext makes uniqueness meaningless and unenforceable."
            )
        super().__init__(*args, **kwargs)

    def contribute_to_class(self, cls: type[models.Model], name: str, private_only: bool = False) -> None:
        super().contribute_to_class(cls, name, private_only=private_only)
        self._column = f"{cls._meta.label_lower}.{name}"
        self.__dict__.pop("_cipher", None)

    @cached_property
    def _cipher(self) -> Fernet:
        if self._column is None:
            raise ImproperlyConfigured("EncryptedField must be bound to a model before use.")
        secret = settings.SECRET_KEY
        if not secret:
            raise ImproperlyConfigured("EncryptedField requires a non-empty SECRET_KEY.")
        kdf = HKDF(algorithm=SHA256(), length=32, salt=None, info=self._column.encode())
        return Fernet(urlsafe_b64encode(kdf.derive(force_bytes(secret))))

    def get_db_prep_save(self, value: Any, connection: Any) -> str | None:
        if isinstance(value, _UnreadableSecret):
            raise value.error()
        if hasattr(value, "as_sql") or hasattr(value, "resolve_expression"):
            raise FieldError(
                "EncryptedField stores only plaintext scalar assignments; "
                "it does not support expression writes (F(), Concat, Value()) or bulk_update()."
            )
        text = super().get_db_prep_save(value, connection)
        if text is None:
            return None
        return self._cipher.encrypt(text.encode()).decode()

    def from_db_value(self, value: str | None, expression: Any, connection: Any) -> str | _UnreadableSecret | None:
        if value is None:
            return None
        try:
            return self._cipher.decrypt(value.encode()).decode()
        except (InvalidToken, UnicodeError):
            return _UnreadableSecret(self._column or "<unbound encrypted field>")

    def get_lookup(self, lookup_name: str) -> Any:
        if lookup_name != "isnull":
            raise FieldError("EncryptedField column is not queryable by value.")
        return super().get_lookup(lookup_name)
