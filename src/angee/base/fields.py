"""Field types shared by Angee models."""

from __future__ import annotations

import base64
import math
from collections.abc import Sequence
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.apps import apps
from django.conf import settings
from django.core.exceptions import FieldError, ImproperlyConfigured, ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.db.models.expressions import Col
from django.db.models.query_utils import DeferredAttribute
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.functional import cached_property
from django_choices_field import TextChoicesField
from django_sqids import SqidsField


class SqidField(SqidsField):
    """A public id encoded from the integer primary key, prefixed per model.

    The field is virtual: it adds no column. A model states only its prefix, as
    ``sqid_prefix = "nte_"``, and the one field inherited from ``SqidMixin``
    reads it when Django binds the field to the concrete class.
    """

    def contribute_to_class(self, cls: type[models.Model], name: str, private_only: bool = False) -> None:
        super().contribute_to_class(cls, name)
        self.prefix = getattr(cls, f"{name}_prefix", "") or self.prefix

    def from_db_value(self, value: Any, expression: Any, connection: Any, *args: Any) -> Any:
        """Pass NULL through: a nullable join selects this column for a missing row."""

        if value is None:
            return None
        return super().from_db_value(value, expression, connection, *args)

    def encode(self, pk: int) -> str:
        """Return the public id of the row with primary key ``pk``."""

        return f"{self.prefix}{self.sqids_instance.encode([pk])}"

    def decode(self, public_id: str) -> int | None:
        """Return the primary key a public id names, or ``None`` when it is not one of ours."""

        return self.get_prep_value(public_id)


class CreatedAtField(models.DateTimeField):
    """Stamp inserts, allowing a one-time source date from TimestampMixin."""

    # Keep mixed datetime expressions and historical migration definitions unchanged.
    @cached_property
    def value_field(self) -> models.DateTimeField:
        """The field Django declares, which types this column in every expression."""

        return models.DateTimeField()

    @cached_property
    def cached_col(self) -> Col:
        return Col(self.model._meta.db_table, self, self.value_field)

    def get_col(self, alias: str, output_field: Any = None) -> Col:
        if output_field is None or output_field == self:
            if alias == self.model._meta.db_table:
                return self.cached_col
            output_field = self.value_field
        return super().get_col(alias, output_field)

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        if add and self.auto_now_add:
            held = model_instance.__dict__
            # A save holds its stated time for each of its calls; a bulk insert calls once per row.
            stated = held.get("_saving_created_at") or held.pop("_stated_created_at", None)
            if stated is not None:
                value = min(stated, timezone.now())
                setattr(model_instance, self.attname, value)
                return value
        return super().pre_save(model_instance, add)

    def deconstruct(self) -> Any:
        name, _path, args, kwargs = super().deconstruct()
        return name, "django.db.models.DateTimeField", args, kwargs


class EmailField(models.EmailField):
    """Shared address spelling rules for mailbox and contact keys."""

    _ASCII_WHITESPACE = "".join(character for character in map(chr, range(128)) if character.isspace())

    def deconstruct(self) -> tuple[str, str, Sequence[Any], dict[str, Any]]:
        """Keep Django's historical field definition for identical storage and ORM behavior."""

        name, _, args, kwargs = super().deconstruct()
        return name, "django.db.models.EmailField", args, kwargs

    @classmethod
    def trim(cls, value: str | None) -> str:
        """Trim ASCII whitespace so a non-ASCII space stays part of the address."""

        return (value or "").strip(cls._ASCII_WHITESPACE)

    @classmethod
    def require_unpadded_address(cls, value: str, *, key: str) -> None:
        """Refuse whitespace that still pads an address after ASCII trimming."""

        trimmed = cls.trim(value)
        if trimmed != trimmed.strip():
            error = ValidationError("An email address has no space at either end.", code="invalid")
            raise ValidationError({key: error})

    @staticmethod
    def _kept(character: str) -> bool:
        """Keep a non-ASCII character whose lowercase is ASCII or changes length."""

        lowered = character.lower()
        return not character.isascii() and (lowered.isascii() or len(lowered) != 1)

    @classmethod
    def normalize_local_part(cls, local: str) -> str:
        """Lowercase a mailbox name while keeping characters such as ``K`` and ``İ``.

        Keep lowercase expansions and Unicode-to-ASCII changes from collapsing
        distinct mailboxes. Lowercase each run between preserved characters as
        a string so context-sensitive casing, such as Greek final sigma, applies.
        """

        runs: list[str] = []
        start = 0
        for index, character in enumerate(local):
            if cls._kept(character):
                runs += (local[start:index].lower(), character)
                start = index + 1
        runs.append(local[start:].lower())
        return "".join(runs)

    @classmethod
    def normalize(cls, value: str | None) -> str:
        """Return the comparison key with a lowercased domain and no IDNA conversion."""

        address = cls.trim(value)
        local, at, domain = address.rpartition("@")
        return f"{cls.normalize_local_part(local)}@{domain.lower()}" if at else cls.normalize_local_part(address)


class StateField(TextChoicesField):
    """A finite state stored as text and read back as its ``TextChoices`` member.

    Declared as ``StateField(choices_enum=Note.Status, default=Note.Status.DRAFT)``.
    The enum is the one source of the allowed values, and state columns are
    indexed because lists filter and group by them.
    """

    def __init__(self, *, choices_enum: type[models.TextChoices] | None = None, **kwargs: Any) -> None:
        kwargs.setdefault("db_index", True)
        super().__init__(choices_enum=choices_enum, **kwargs)


class ColorField(models.CharField):
    """A colour stored as ``#rrggbb``. Blank means no colour."""

    default_validators = (RegexValidator(r"^#[0-9a-fA-F]{6}$", "Enter a colour as #rrggbb."),)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("max_length", 7)
        super().__init__(*args, **kwargs)


class ModelLabelField(models.CharField):
    """The name of an installed model, stored as Django's ``app_label.ModelName``.

    Any spelling Django accepts (``"notes.note"``) is stored in the one
    canonical form (``"notes.Note"``); a name no installed model has is refused.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("max_length", 100)
        super().__init__(*args, **kwargs)

    @staticmethod
    def get_model(label: str) -> type[models.Model]:
        """Return the installed model a label names, or raise ``ValidationError``."""

        try:
            return apps.get_model(label)
        except (LookupError, ValueError) as error:
            raise ValidationError(f"Unknown model label {label!r}.") from error

    def to_python(self, value: Any) -> Any:
        value = super().to_python(value)
        return self.get_model(value)._meta.label if value else value

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        """Store the canonical label even when the caller skipped validation."""

        value = self.to_python(super().pre_save(model_instance, add))
        setattr(model_instance, self.attname, value)
        return value


class _EncryptedAttribute(DeferredAttribute):
    """Keep a broken token local to the attribute that needs it."""

    def __set__(self, instance: models.Model, value: Any) -> None:
        instance.__dict__[self.field.attname] = value

    def __get__(self, instance: models.Model | None, cls: type[models.Model] | None = None) -> Any:
        value = super().__get__(instance, cls)
        if isinstance(value, InvalidToken):
            raise ImproperlyConfigured(f"Cannot decrypt {self.field}. Check SECRET_KEY and the field label.")
        return value


class EncryptedField(models.TextField):
    """Fernet text keyed by SECRET_KEY and column identity. Migrate data before renaming or rotating."""

    descriptor_class = _EncryptedAttribute

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self.unique:
            raise ImproperlyConfigured("EncryptedField cannot be unique or a primary key.")

    def _fernet(self) -> Fernet:
        label = f"{self.model._meta.label_lower}.{self.name}"
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=label.encode()).derive(
            force_bytes(settings.SECRET_KEY)
        )
        return Fernet(base64.urlsafe_b64encode(key))

    def get_db_prep_save(self, value: Any, connection: Any) -> str | None:
        if hasattr(value, "as_sql") or isinstance(value, InvalidToken):
            raise FieldError("EncryptedField requires a plaintext value.")
        text = super().get_db_prep_save(value, connection=connection)
        return None if text is None else self._fernet().encrypt(text.encode()).decode()

    def from_db_value(self, value: str | None, expression: Any, connection: Any) -> str | InvalidToken | None:
        if value is None:
            return None
        try:
            return self._fernet().decrypt(value.encode()).decode()
        except InvalidToken:
            return InvalidToken()

    def get_lookup(self, lookup_name: str) -> Any:
        if lookup_name != "isnull":
            raise FieldError("EncryptedField supports only isnull lookups.")
        return super().get_lookup(lookup_name)


class FractionalRankExhausted(ValidationError, ValueError):
    """The ordering group needs rebalancing before another rank can fit."""


class FractionalRankField(models.FloatField):
    """Manual ordering within one UniqueConstraint. The caller serializes inserts per group.

    Omitted ranks append on save. Assign explicit ranks before a multi-row insert.
    """

    STEP = 1024.0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("blank", True)
        kwargs.setdefault("db_index", True)
        super().__init__(*args, **kwargs)

    def to_python(self, value: Any) -> float | None:
        rank = super().to_python(value)
        if rank is not None and not math.isfinite(rank):
            raise ValidationError("Fractional ranks must be finite.", code="non_finite_rank")
        return rank

    def get_prep_value(self, value: Any) -> float | None:
        return self.to_python(value)

    def pre_save(self, model_instance: models.Model, add: bool) -> float:
        rank = super().pre_save(model_instance, add)
        if rank is not None:
            return rank
        model = type(model_instance)
        groups = [
            constraint.fields for constraint in model._meta.constraints
            if isinstance(constraint, models.UniqueConstraint) and self.name in constraint.fields
        ]
        if len(groups) != 1:
            raise ImproperlyConfigured(f"{self} needs one UniqueConstraint to infer its ordering group.")
        group = {}
        for name in groups[0]:
            if name != self.name:
                attr = model._meta.get_field(name).attname
                group[attr] = getattr(model_instance, attr)
        rows = model._base_manager.filter(**group).order_by(f"-{self.name}")
        previous = rows.values_list(self.name, flat=True).first()
        rank = self.get_append_rank(previous)
        setattr(model_instance, self.attname, rank)
        return rank

    @classmethod
    def get_append_rank(cls, previous: float | None) -> float:
        return cls.get_rank_between(previous, None)

    @classmethod
    def get_rank_between(cls, previous: float | None, following: float | None) -> float:
        """Use one step at either end and a strict midpoint inside a list."""
        if any(not math.isfinite(v) for v in (previous, following) if v is not None):
            raise ValueError("Ordering neighbors must be finite.")
        if following is None:
            rank = cls.STEP if previous is None else previous + cls.STEP
        elif previous is None:
            rank = following - cls.STEP
        elif previous >= following:
            raise ValueError("Ordering neighbors must be strictly increasing.")
        else:
            rank = previous / 2 + following / 2
        if (previous is not None and rank <= previous) or (following is not None and rank >= following):
            raise FractionalRankExhausted("No representable rank remains between these neighbors.")
        return rank
