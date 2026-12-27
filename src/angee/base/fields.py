"""Field types shared by Angee models."""

from __future__ import annotations

import base64
import copyreg
import math
from collections.abc import Callable, Iterable, Sequence
from copy import copy
from enum import Enum
from functools import cache, partialmethod
from typing import Any, Protocol, cast, runtime_checkable

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.apps import apps
from django.conf import settings
from django.core import checks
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

from angee.base.implementations import (
    RegistryBase,
    check_impl_registry,
    impl_registry,
    resolve_impl_class,
)


class SqidField(SqidsField):
    """A public id encoded from the integer primary key, prefixed per model.

    The field is virtual: it adds no column. A model states only its prefix, as
    ``sqid_prefix = "nte_"``, and the one field inherited from ``SqidMixin``
    reads it when Django binds the field to the concrete class.
    """

    def contribute_to_class(self, cls: type[models.Model], name: str, private_only: bool = False) -> None:
        super().contribute_to_class(cls, name)
        self.prefix = getattr(cls, f"{name}_prefix", "") or self.prefix
        if self.prefix and not self.prefix.endswith("_"):
            self.prefix += "_"

    def from_db_value(self, value: Any, expression: Any, connection: Any, *args: Any) -> Any:
        """Pass NULL through: a nullable join selects this column for a missing row."""

        if value is None:
            return None
        return super().from_db_value(value, expression, connection, *args)

    def encode(self, pk: int) -> str:
        """Return the public id of the row with primary key ``pk``."""

        return self.from_db_value(pk, None, None)

    def decode(self, public_id: str) -> int | None:
        """Return the primary key a public id names, or ``None`` when it is not one of ours."""

        if not isinstance(public_id, str) or not public_id:
            return None
        # Sqids can decode noncanonical strings. Accept only the id we would issue.
        pk = self.get_prep_value(public_id)
        try:
            return pk if pk is not None and self.encode(pk) == public_id else None
        except ValueError:
            # A malformed string can decode beyond the codec's integer range.
            return None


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


class StateAssignmentGuard(Protocol):
    """A declaration validates writes without making its field import a model owner."""

    def assign(
        self, instance: models.Model, field: StateField, value: Any, load: Callable[[], Any],
    ) -> None: ...


class StateAttribute(DeferredAttribute):
    """Use Django's native field descriptor, delegating only declared guarded writes."""

    def __set__(self, instance: models.Model, value: Any) -> None:
        field = cast(StateField, self.field)
        if field.transition_guard is None:
            instance.__dict__[field.attname] = value
        else:
            field.transition_guard.assign(instance, field, value, lambda: self.__get__(instance, type(instance)))


class StateField(TextChoicesField):
    """A finite state stored as text and read back as its ``TextChoices`` member.

    Declared as ``StateField(choices_enum=Note.Status, default=Note.Status.DRAFT)``.
    The enum is the one source of the allowed values, and state columns are
    indexed because lists filter and group by them.
    """

    descriptor_class = StateAttribute
    transition_guard: StateAssignmentGuard | None = None

    def __init__(self, *, choices_enum: type[models.TextChoices] | None = None, **kwargs: Any) -> None:
        kwargs.setdefault("db_index", True)
        super().__init__(choices_enum=choices_enum, **kwargs)

    def contribute_to_class(
        self, cls: type[models.Model], name: str, private_only: bool = False,
    ) -> None:
        """Keep a declaration's guard when Django reconstructs an inherited field.

        Abstract field copies carry the guard directly. A native clone is built
        from migration arguments, so recover the same declaration from its
        source model's field, in Django MRO order, without changing the model.
        """

        super().contribute_to_class(cls, name, private_only=private_only)
        if self.transition_guard is not None:
            return
        for parent in cls.__mro__[1:]:
            # The installed descriptor owns this forward field. Options.get_field
            # may build reverse relations before pending model lookups finish.
            descriptor = parent.__dict__.get(name)
            if not isinstance(descriptor, StateAttribute):
                continue
            inherited = descriptor.field
            if isinstance(inherited, StateField) and inherited.transition_guard is not None:
                self.transition_guard = inherited.transition_guard
                break

    def to_python(self, value: Any) -> Any:
        """Accept enum names as well as stored values on guarded fields."""
        if self.transition_guard is not None:
            member = enum_member_for(self.choices_enum, value)
            if member is not None:
                return member
        return super().to_python(value)


def enum_member_for(choices_enum: Any, value: Any) -> Any | None:
    """Return the enum member represented by ``value`` or ``None`` when unknown."""

    if isinstance(value, choices_enum):
        return value
    raw = value.value if isinstance(value, Enum) else value
    text = str(raw).strip()
    if not text:
        return None
    member = choices_enum.__members__.get(text)
    if member is not None:
        return member
    try:
        return choices_enum(raw)
    except ValueError:
        return None


class ToneField(StateField):
    """A semantic palette choice displayed as a tone chip."""

    angee_widget = "tone"


HEX_COLOR_VALIDATOR = RegexValidator(r"^#[0-9a-fA-F]{6}$", "Enter a colour as #rrggbb.")


class ColorField(models.CharField):
    """A colour stored as ``#rrggbb``. Blank means no colour."""

    angee_widget = "color"
    default_validators = (HEX_COLOR_VALIDATOR,)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("max_length", 7)
        super().__init__(*args, **kwargs)


def strip_null_bytes(value: Any) -> Any:
    """Remove NUL, which PostgreSQL refuses in text and JSON, from strings and JSON keys and values."""

    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {strip_null_bytes(key): strip_null_bytes(item) for key, item in value.items()}
    if isinstance(value, list):
        return [strip_null_bytes(item) for item in value]
    if isinstance(value, tuple):
        return tuple(strip_null_bytes(item) for item in value)
    return value


class DiagnosticTextField(models.TextField):
    """Error or diagnostic text, stored without NUL and cut to ``max_length``, never refused."""

    def __init__(self, *args: Any, max_length: int | None = 8192, **kwargs: Any) -> None:
        if max_length is None or max_length < 1:
            raise ValueError("DiagnosticTextField needs a positive max_length.")
        super().__init__(*args, max_length=max_length, **kwargs)

    def _bounded(self, value: Any) -> Any:
        return strip_null_bytes(value)[: self.max_length] if isinstance(value, str) else value

    def get_prep_value(self, value: Any) -> Any:
        """Bound the text on every write, ``QuerySet.update()`` included."""

        return self._bounded(super().get_prep_value(value))

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        """Keep the instance equal to what is stored."""

        value = self._bounded(super().pre_save(model_instance, add))
        setattr(model_instance, self.attname, value)
        return value


class ModelLabelField(models.CharField):
    """The name of an installed model, stored as Django's ``app_label.ModelName``.

    Any spelling Django accepts (``"notes.note"``) is stored in the one
    canonical form (``"notes.Note"``); a name no installed model has is refused
    on write. Lookups pass other text through, so substring filters and labels
    of removed models still query.
    """

    angee_widget = "modelLabel"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("max_length", 100)
        super().__init__(*args, **kwargs)

    @staticmethod
    def get_model(label: str) -> type[models.Model]:
        """Return the installed model a label names, or raise ``ValueError``."""

        try:
            return apps.get_model(label)
        except (LookupError, ValueError) as error:
            raise ValueError(f"Unknown model label {label!r}.") from error

    @classmethod
    def normalize(cls, value: str) -> str:
        """Return the canonical label, or raise ``ValidationError`` for an unknown one."""

        if not value:
            return value
        try:
            return cls.get_model(value)._meta.label
        except ValueError as error:
            raise ValidationError(str(error)) from error

    def get_prep_value(self, value: Any) -> Any:
        value = super().get_prep_value(value)
        try:
            return self.normalize(value) if isinstance(value, str) else value
        except ValidationError:
            return value

    def validate(self, value: Any, model_instance: models.Model | None) -> None:
        """Refuse an unknown label in ``full_clean()``, so a form shows it under the field.

        Non-editable fields are skipped, as Django's ``validate()`` skips them; a write still refuses them.
        """

        super().validate(value, model_instance)
        if self.editable and isinstance(value, str):
            self.normalize(value)

    def get_db_prep_save(self, value: Any, connection: Any) -> Any:
        """Refuse an unknown label on every write, ``QuerySet.update()`` included."""

        if isinstance(value, str):
            value = self.normalize(value)
        return super().get_db_prep_save(value, connection)

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        """Keep the instance equal to what is stored."""

        value = self.normalize(super().pre_save(model_instance, add))
        setattr(model_instance, self.attname, value)
        return value


@cache
def _column_fernet(label: str, secret_key: str) -> Fernet:
    """Derive one column's Fernet from SECRET_KEY, once per label and key."""

    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=label.encode()).derive(force_bytes(secret_key))
    return Fernet(base64.urlsafe_b64encode(key))


class _EncryptedAttribute(DeferredAttribute):
    """Keep a broken token local to the attribute that needs it."""

    def __set__(self, instance: models.Model, value: Any) -> None:
        instance.__dict__[self.field.attname] = value

    def __get__(self, instance: models.Model | None, cls: type[models.Model] | None = None) -> Any:
        value = super().__get__(instance, cls)
        if isinstance(value, InvalidToken):
            raise ImproperlyConfigured(
                f"Cannot decrypt {self.field.model._meta.label_lower}.{self.field.name}. "
                "Check SECRET_KEY and the field label."
            )
        return value


class EncryptedField(models.TextField):
    """Fernet text keyed by SECRET_KEY and column identity. Migrate data before renaming or rotating."""

    descriptor_class = _EncryptedAttribute

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self.unique:
            raise ImproperlyConfigured("EncryptedField cannot be unique or a primary key.")

    def _fernet(self) -> Fernet:
        return _column_fernet(f"{self.model._meta.label_lower}.{self.name}", settings.SECRET_KEY)

    def get_db_prep_save(self, value: Any, connection: Any) -> str | None:
        if isinstance(value, InvalidToken):
            raise ImproperlyConfigured(f"Cannot save {self.model._meta.label_lower}.{self.name}: it was not decrypted.")
        if hasattr(value, "as_sql"):
            raise FieldError(
                "EncryptedField stores only plaintext; it does not support expression writes "
                "(F(), Concat, Value()) or bulk_update()."
            )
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
            raise FieldError("EncryptedField column is not queryable by value; only isnull works.")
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

    def get_default(self) -> Any:
        """Allocate omitted ranks on save even when the column has a database backfill default."""
        return super().get_default() if self.has_default() else None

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
        rows = type(model_instance)._base_manager.db_manager(
            model_instance._state.db, hints={"instance": model_instance},
        )
        previous = rows.filter(**self._group(model_instance)).aggregate(last=models.Max(self.name))["last"]
        rank = self.get_append_rank(previous)
        setattr(model_instance, self.attname, rank)
        return rank

    def _group(self, model_instance: models.Model) -> dict[str, Any]:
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
        return group

    def stage_moves(
        self, rows: models.QuerySet, moves: Sequence[models.Model], requested: Iterable[Any]
    ) -> None:
        """Free moving ranks under the caller's group lock, keeping loaded rows intact for validation."""

        if not moves:
            return
        groups = models.Q()
        for group in {tuple(self._group(row).items()) for row in moves}:
            groups |= models.Q(**dict(group))
        stored = rows.model._base_manager.using(rows.db).filter(groups)
        previous = stored.aggregate(last=models.Max(self.name))["last"]
        for value in requested:
            rank = self.to_python(value)
            if rank is not None and (previous is None or rank > previous):
                previous = rank
        staged = []
        for row in moves:
            previous = self.get_append_rank(previous)
            temporary = copy(row)
            setattr(temporary, self.attname, previous)
            staged.append(temporary)
        rows.bulk_update(staged, [self.name])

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


@runtime_checkable
class LoadedValues(Protocol):
    """A row that remembers the values its held-value columns were loaded with (``ImplDefaultsMixin``)."""

    def loaded_value(self, field: models.Field) -> Any:
        """The value ``field`` held when the row was loaded, or ``None`` when it was not loaded."""
        ...


class HeldValueMixin(models.Field):
    """Keep a value the column's write rule refuses, on the row that already stores it.

    A rule that tightens (a registry that retires a key, a credential format that
    narrows) leaves stored rows holding values it now refuses. Such a row still
    saves its other fields: ``full_clean`` and a save that leave the column as it
    is do not judge it again (:meth:`holds`), and the update writes the column as
    itself (:meth:`pre_save`), so a stale read never writes the value back over
    one changed since. Writing a refused value the row does not hold, an insert,
    ``QuerySet.update`` and ``bulk_update`` are judged as any write is. The field
    declares its rule in :meth:`refuses`.
    """

    def refuses(self, value: Any) -> bool:
        """Whether the column's write rule refuses ``value``; the field declares it."""

        raise NotImplementedError(f"{type(self).__name__} declares the values its write rule refuses.")

    def holds(self, instance: models.Model, value: Any) -> bool:
        """Whether ``instance``, a stored row, holds ``value``, one :meth:`refuses`, so an update keeps it.

        A row that remembers the values it was loaded with (:class:`LoadedValues`)
        answers from them, reading nothing: the value an update not changing it
        keeps, even once another save has moved the stored row, as the update then
        writes the column as itself. Any other row reads the column as it stands,
        structurally (the model's ``_base_manager``, unscoped and unaudited). A new
        row holds nothing.
        """

        if instance._state.adding or instance.pk is None or not self.refuses(value):
            return False
        if isinstance(instance, LoadedValues) and (loaded := instance.loaded_value(self)) is not None:
            return bool(loaded == value)
        stored = (
            type(instance)._base_manager.using(instance._state.db).filter(pk=instance.pk)
            .values_list(self.attname, flat=True).first()
        )
        return stored is not None and stored == value

    def clean(self, value: Any, model_instance: models.Model | None) -> Any:
        """Clean ``value`` as input, except one the rule refuses that the stored row holds (:meth:`holds`)."""

        if model_instance is not None and self.holds(model_instance, value):
            return value
        return super().clean(value, model_instance)

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        """Write a held value back as the column itself, on an update of the row holding it."""

        value = super().pre_save(model_instance, add)
        if not add and not hasattr(value, "as_sql") and self.holds(model_instance, value):
            return models.F(self.attname)
        return value


def create_only_selectors(model: type[models.Model]) -> tuple[str, ...]:
    """The names of ``model``'s implementation columns declared ``create_only``, in field order.

    The resource layer reads them once: it adds them to an update input and publishes them in the
    resource's metadata, while the model's save decides when one may change (a repair).
    """

    return tuple(
        field.name for field in model._meta.concrete_fields if isinstance(field, ImplClassField) and field.create_only
    )


class ImplClassField[T: RegistryBase = RegistryBase](HeldValueMixin, TextChoicesField):
    """A column naming a non-model implementation class by a short key.

    The base names the Django setting that maps keys to dotted import paths.
    Addons contribute impls into that setting through autoconfig, making
    the key set closed at composition time. The field renders as a
    ``TextChoices`` enum and resolves only configured, trusted paths.

    A stored key its choices do not name (one a later release retired, or one
    another process's registry holds) still loads, lists and filters, as its
    text, and resolving it raises. Its GraphQL read is null, so the row's list
    and record still answer. An update does not validate such a key it is not
    changing (``HeldValueMixin.holds``): the row saves its other fields, a whole-row save
    and ``full_clean`` included, and keeps the key, so a person, a sync job, a
    lifecycle change or a rolling deploy's other release goes on with it.
    Nothing writes such a key the row does not already hold: choosing another
    is validated as any write is, and an insert, ``bulk_update`` or
    ``QuerySet.update`` has no stored row to keep, so each refuses it. A
    ``create_only`` selector holding such a key may move, once, to a registered
    key (``ImplDefaultsMixin.save``): the config its implementations own is
    carried over (``ImplBase.carried_config``), the new key is written only
    while the row still holds the old one, and afterwards the selector is
    create-only again. A repair's config is what the chosen implementation
    carries over, valid by construction (a kept value it refuses takes its
    default; a key it does not read is dropped), which the repair read shows
    before the save; a config sent with the selector is validated as sent. A
    repair saved with ``update_fields`` names the config too, or is refused. A stale row
    (loaded before its stored key moved) that would write another config is
    refused as stale. Every update input of an Angee resource carries its
    model's create-only selectors (:func:`create_only_selectors`), and its
    metadata publishes them, so only the model decides when one may change.
    ``check --database`` (``angee.E052``) names such rows.

    Reads forgive and writes do not: a lookup matches what a person or a URL
    may spell (``" local "``, the member's name ``"LOCAL"``), while a write
    stores only the registry's key as the registry spells it, so a typo in
    code keeps failing loudly, except where a model or the GraphQL input
    normalises the key first: an ``ImplDefaultsMixin`` insert
    (``prepare_impl_defaults``) and a GraphQL input, which maps the enum's
    name to its key, both store ``"STUB"`` as ``stub``.
    """

    def __init__(
        self,
        base_class: type[T] | None = None,
        *,
        registry_setting: str = "",
        create_only: bool = False,
        **kwargs: Any,
    ) -> None:
        """Bind the implementation base and build the enum from the registry keys."""

        if base_class is not None and not isinstance(base_class, type):
            raise ImproperlyConfigured("ImplClassField base_class must be a type.")
        if base_class is not None and registry_setting:
            raise ImproperlyConfigured("ImplClassField registry_setting is only for historical migration fields.")
        self.base_class = base_class
        self.registry_setting = base_class.registry_setting if base_class is not None else registry_setting
        self.create_only = create_only
        self._historical_default = kwargs.get("default")
        kwargs.setdefault("max_length", 100)
        super().__init__(choices_enum=self._build_enum(), **kwargs)

    def deconstruct(self) -> tuple[str, str, Sequence[Any], dict[str, Any]]:
        """Emit a plain varchar column and rebuild the enum from settings on reconstruct."""

        name, path, args, kwargs = super().deconstruct()
        kwargs.pop("choices", None)
        kwargs["registry_setting"] = self.registry_setting
        if self.create_only:
            kwargs["create_only"] = True
        return name, path, args, kwargs

    def check(self, **kwargs: Any) -> list[checks.CheckMessage]:
        """Validate this selector and every entry of its bound implementation mapping."""

        errors = super().check(**kwargs)
        if not isinstance(self.base_class, type):
            errors.append(
                checks.Error(
                    "ImplClassField requires a base_class type.",
                    hint="Pass the implementation base as the first argument.",
                    obj=self,
                    id="angee.E001",
                )
            )
        if not self.registry_setting:
            errors.append(
                checks.Error(
                    "ImplClassField requires registry_setting naming the key->path mapping.",
                    obj=self,
                    id="angee.E002",
                )
            )
        elif isinstance(self.base_class, type):
            errors.extend(check_impl_registry(self.base_class, obj=self))
        return errors

    def contribute_to_class(
        self,
        cls: type[models.Model],
        name: str,
        private_only: bool = False,
    ) -> None:
        """Bind a native get_<field>_impl accessor while Django builds the model."""
        super().contribute_to_class(cls, name, private_only=private_only)
        accessor = f"get_{self.name}_impl"
        if accessor in cls.__dict__:
            raise ImproperlyConfigured(f"{cls.__name__}.{accessor} collides with implementation field {name!r}.")
        setattr(cls, accessor, partialmethod(_resolve_bound_implementation, field=self))

    refuses_unknown_keys = True
    """Whether writing the column refuses a key outside this field's choices.

    A history copy records the key its live row saved, so its owner turns this off.
    """

    def has_key(self, value: Any) -> bool:
        """Whether ``value`` names one of this field's choices."""

        return self.key_for(value) in {member.value for member in self.choices_enum}

    def refuses(self, value: Any) -> bool:
        """Whether writing ``value`` is refused: a key the choices do not name (``HeldValueMixin``).

        A row that stores such a key keeps it through an update that leaves it
        (``HeldValueMixin.holds``), answered from the key the row was loaded with
        where the row remembers it (``ImplDefaultsMixin.loaded_value``).
        """

        return value not in self.empty_values and not self.has_key(value)

    def invalid_key(self, value: Any) -> ValidationError:
        """The field's plain refusal of ``value``, naming the key and nothing internal."""

        return ValidationError(self.error_messages["invalid_choice"], code="invalid_choice", params={"value": value})

    def to_python(self, value: Any) -> Any:
        """Convert an input value as the enum field does, refusing a key outside the choices with the plain message.

        Input reaches the field here: ``full_clean``, a model form, a
        deserialized fixture, a source statement's members. Loading and lookups
        do not (:meth:`from_db_value`, :meth:`get_prep_value`).
        """

        if value not in self.empty_values and not self.has_key(value):
            raise self.invalid_key(value)
        return super().to_python(value)

    def from_db_value(self, value: Any, expression: Any, connection: Any) -> Any:
        """Load a stored key as its member, or as the stored text once the choices no longer name it."""

        if value in self.empty_values:
            return None
        try:
            return self.choices_enum(value)
        except ValueError:
            return value

    def get_prep_value(self, value: Any) -> Any:
        """Prepare a value as its canonical key (:meth:`key_for`): the member where the choices name it, else its text.

        ``" base "`` and the member's name ``"BASE"`` both prepare as ``base``,
        so a filter finds the rows that store a key whichever spelling it is
        given, and one on a key the choices no longer name finds those rows too;
        :meth:`get_db_prep_save` refuses to write either such a key or a
        spelling other than the registry's. Input keeps :meth:`to_python`'s
        stricter conversion.
        """

        if value in self.empty_values:
            return super().get_prep_value(value)
        key = self.key_for(models.Field.get_prep_value(self, value))
        return self.choices_enum(key) if self.has_key(key) else key

    def get_db_prep_save(self, value: Any, connection: Any) -> Any:
        """Refuse writing anything but a key the choices name, spelled as the registry spells it.

        That holds for every value the field prepares: a plain value in an
        insert, an update, ``QuerySet.update`` or ``bulk_update``, and a
        ``Value``'s literal, top-level or typed as this field. ``" local "`` and
        the member's name ``"LOCAL"`` are refused as any unknown key is, though
        a lookup reads them as ``local`` (:meth:`get_prep_value`). Any other
        expression (``F``, ``Subquery``, ``Cast``, ``Case``, or a ``Value``
        inside one) is not checked: it writes what it computes. The write runs
        after the save's REBAC gates, so a caller who may not save the row gets
        that refusal. A stored row saves a key its choices name, even once the
        registry dropped it; a save that leaves the column out writes nothing
        here, and an update writes back the key its row holds as the column itself
        (``HeldValueMixin.pre_save``). A history copy and a historical migration field write a key
        the choices no longer name (the one their row stored), but they refuse
        another spelling of a key the choices name as every field does.
        """

        written = value.value if isinstance(value, models.Value) else value
        spelled = written.value if isinstance(written, Enum) else written
        if (
            not hasattr(written, "as_sql")
            and written not in self.empty_values
            and spelled not in tuple(member.value for member in self.choices_enum)
            and (self.has_key(spelled) or (self.refuses_unknown_keys and self.base_class is not None))
        ):
            raise ValidationError({self.name: self.invalid_key(written)})
        return super().get_db_prep_save(value, connection)

    def resolve_class(self, key: Any, *, default: str | None = None) -> type[T]:
        """Return the impl class the configured mapping binds to ``key``.

        A key the mapping does not bind raises ``ImproperlyConfigured`` naming
        this field, the key and the registry's setting, where the class is
        needed: never at load.
        """

        if self.base_class is None:
            raise ImproperlyConfigured("Historical implementation fields do not resolve runtime classes.")
        selected = self.key_for(key if key is not None else default)
        if not selected and default is not None:
            selected = self.key_for(default)
        return resolve_impl_class(self.base_class, selected, owner=str(self))

    def registered_keys(self) -> tuple[str, ...]:
        """Return this field's configured implementation keys in deterministic order."""

        return tuple(sorted(impl_registry(self.registry_setting)))

    def resolve_for(self, instance: models.Model, *, default: str | None = None) -> type[T]:
        """Return the impl class selected by this field on ``instance``."""

        return self.resolve_class(getattr(instance, self.attname), default=default)

    def key_for(self, value: Any) -> str:
        """Return the canonical registry key for a stored/input enum-ish value."""

        if value in (None, ""):
            return ""
        member = enum_member_for(cast(Any, self.choices_enum), value)
        if member is not None:
            return str(member.value)
        return str(value.value if isinstance(value, Enum) else value).strip()

    def _build_enum(self) -> type[models.TextChoices]:
        """Return a ``TextChoices`` enum over the registered keys, in deterministic order."""

        if self.base_class is None:
            # Migration-state fields retain their serialized setting, even after
            # the active base and its setting have changed or been retired.
            try:
                keys = tuple(sorted(impl_registry(self.registry_setting)))
            except AttributeError:
                # Django's retained migration state outlives retired addon settings.
                keys = ()
            if not keys:
                default = self._historical_default
                keys = (default if isinstance(default, str) and default else "historical",)
            return _impl_choices_enum(self.registry_setting, keys)
        return impl_choices_enum(self.base_class)


def _resolve_bound_implementation[T: RegistryBase](
    instance: models.Model,
    *,
    field: ImplClassField[T],
    default: str | None = None,
) -> type[T]:
    return field.resolve_for(instance, default=default)


def impl_choices_enum(base_class: type[RegistryBase]) -> type[models.TextChoices]:
    """Return the shared native enum for the current non-empty registry key set."""

    registry_setting = base_class.registry_setting
    keys = tuple(sorted(impl_registry(registry_setting)))
    if not keys:
        raise ImproperlyConfigured(
            f"Implementation registry settings.{registry_setting} is empty; "
            "at least one implementation is required to build its enum."
        )
    return _impl_choices_enum(registry_setting, keys)


@cache
def _impl_choices_enum(registry_setting: str, keys: tuple[str, ...]) -> type[models.TextChoices]:
    """Share enum identity across projections while settings changes select new keys.

    The enum is built at runtime, so no module holds it by name, as one holds a
    ``TextChoices`` whose members pickle by reference. Each member pickles
    instead, through :func:`copyreg.pickle`, as its registry, key set and value
    (:func:`_impl_choice`), and unpickles without reading settings, as that very
    member in any process with the same key set. A queryset, a loaded row, or a
    compiled permission statement holding an implementation key then pickles too.

    A process whose registry holds other keys unpickles a member of an enum over
    the pickling process's keys: it equals and hashes as its key, and the field
    takes it as that key's text. A key its choices name becomes the current
    member; any other filters as its text and is refused as input or as a write.
    A pickler with a private ``dispatch_table`` that leaves out copyreg's does
    not see the reduction and refuses the member.
    """

    core = registry_setting.removeprefix("ANGEE_").removesuffix("_CLASSES")
    camel = "".join(part.capitalize() for part in core.split("_") if part)
    members = [(key.upper(), (key, key)) for key in keys]
    enum = models.TextChoices(f"{camel or 'Impl'}Impl", members)
    copyreg.pickle(enum, lambda member: (_impl_choice, (registry_setting, keys, member.value)))
    return enum


def _impl_choice(registry_setting: str, keys: tuple[str, ...], value: str) -> models.TextChoices:
    """Return the member ``value`` of the enum over ``keys``: how an implementation key unpickles.

    Every stored pickle of a key names this function by its dotted path, and
    cache entries outlive a deploy: renaming or moving it needs a cache flush.
    """

    return _impl_choices_enum(registry_setting, keys)(value)
