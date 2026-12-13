"""Configured field bindings for trusted Python record mappings."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import InvalidOperation
from typing import TYPE_CHECKING, Any, ClassVar

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured, ValidationError
from import_export.fields import Field
from pydantic import BaseModel, ConfigDict, TypeAdapter
from pydantic import Field as ConfigField

from angee.base.implementations import ImplBase
from angee.base.models.merge import MergeableMixin
from angee.base.models.trash import TrashMixin
from angee.base.serialization import canonical_json

if TYPE_CHECKING:
    from django.db.models import Model

    from angee.integrate.models import Integration, RecordLink, SyncStream


_PROJECTION_ADAPTER = TypeAdapter(dict[str, Any], config=ConfigDict(ser_json_inf_nan="constants"))


@dataclass(frozen=True, slots=True)
class MappingProjection:
    """Comparable JSON values and the digest of any local references they depend on."""

    values: dict[str, Any]
    dependency_digest: str = ""


class ReplicaPartition(BaseModel):
    """An exact stream and partition under the mapping's connection."""

    model_config = ConfigDict(extra="forbid")

    key: str = ConfigField(min_length=1)
    partition: str = ""

    def target[ModelT: Model](self, integration: Integration, external_key: str, model: type[ModelT]) -> ModelT | None:
        """Read the observing target from this partition's current generation when it is a live ``model`` row.

        A target of another type, in the trash, or merged into another record
        is no reference to it.
        """
        streams = apps.get_model("integrate", "SyncStream").objects
        current = streams.current_for_bridge(integration, key=self.key).filter(partition=self.partition)
        link = (
            apps.get_model("integrate", "RecordLink").objects.live_containers()
            .filter(stream__in=current, external_key=external_key).first()
        )
        target = link.target if link is not None else None
        if not isinstance(target, model):
            return None
        if (isinstance(target, TrashMixin) and target.is_trashed) or (
            isinstance(target, MergeableMixin) and target.merged_into_id is not None
        ):
            return None
        return target

    @staticmethod
    def relation_keys(value: Any) -> list[str]:
        """Read provider-decoded relation IDs without counting repeated keys twice."""
        if value is None:
            return []
        if not isinstance(value, list) or any(not isinstance(key, str) or not key for key in value):
            raise ValueError("A relation input must be a list of source record keys.")
        return sorted(set(value))


class FieldMapping(ImplBase):
    """Bind configured source IDs to native import-export fields, then land through a target owner.

    Addons contribute classes through `ANGEE_FIELD_MAPPING_CLASSES.<key>`.
    The provider owns property decoding and calls :meth:`select` to retain
    just the bound inputs, :meth:`clean` to convert them, and :meth:`project`
    to produce comparable JSON evidence. Conversion or projection may raise
    `ValueError` for a record-local refusal; the provider records safe details
    without source values. Apply receives the same evidence in the driver's
    savepoint and does database work only.
    """

    registry_setting = "ANGEE_FIELD_MAPPING_CLASSES"
    check_config_form_spec = False
    version: ClassVar[int] = 1
    """Increase when the mapping's conversion, projection or writes change."""

    target_model: ClassVar[str] = ""
    """Django model label of the linked target or its common parent."""

    fields: ClassVar[Mapping[str, Field]] = {}
    """Logical slots and native fields with distinct, nonempty column names."""

    required_fields: ClassVar[frozenset[str]] = frozenset()
    """Slots that must be bound in the provider's configuration."""

    @classmethod
    def validate_field_map(cls, field_map: Mapping[str, str]) -> None:
        """Validate the declaration and operator bindings before reading any records."""

        if type(cls.version) is not int or cls.version < 1:
            raise ImproperlyConfigured(f"{cls.__name__} must declare a positive integer version.")
        if not cls.target_model or cls.target_model.count(".") != 1:
            raise ImproperlyConfigured(f"{cls.__name__} must declare a target model label.")
        if any(not isinstance(field, Field) for field in cls.fields.values()):
            raise ImproperlyConfigured(f"{cls.__name__} must declare native import-export fields.")
        columns = [field.column_name for field in cls.fields.values()]
        if not all(columns) or len(columns) != len(set(columns)):
            raise ImproperlyConfigured(f"{cls.__name__} needs distinct nonempty field column names.")
        if undeclared := cls.required_fields - cls.fields.keys():
            raise ImproperlyConfigured(f"{cls.__name__} requires undeclared fields: {', '.join(sorted(undeclared))}.")
        if unknown := field_map.keys() - cls.fields.keys():
            raise ValidationError({"field_map": f"Unknown mapping fields: {', '.join(sorted(unknown))}."})
        if missing := cls.required_fields - field_map.keys():
            raise ValidationError({"field_map": f"Required mapping fields: {', '.join(sorted(missing))}."})
        if any(not isinstance(source, str) or not source.strip() for source in field_map.values()):
            raise ValidationError({"field_map": "Each bound field needs a source property ID."})

    def select(self, row: Mapping[str, Any], field_map: Mapping[str, str]) -> dict[str, Any]:
        """Retain bound values keyed by source ID. A missing ID differs from a present null."""

        selected = {}
        for slot, source in field_map.items():
            if source not in row:
                raise ValueError(f"Missing source property for {slot}.")
            selected[source] = row[source]
        return selected

    def clean(
        self, row: Mapping[str, Any], field_map: Mapping[str, str], *, config: BaseModel | None = None,
    ) -> dict[str, Any]:
        """Call native field cleaners using declared columns and return values keyed by logical slot."""

        selected = self.select(row, field_map)
        inputs = {self.fields[slot].column_name: selected[source] for slot, source in field_map.items()}
        try:
            return {slot: self.fields[slot].clean(inputs, config=config) for slot in field_map}
        except (InvalidOperation, OverflowError) as error:
            # Native numeric widgets can signal malformed input without a ValueError.
            raise ValueError("A mapped number could not be converted.") from error

    def project(
        self, row: Mapping[str, Any], *, integration: Integration, external_key: str, config: BaseModel | None,
    ) -> MappingProjection:
        """Project cleaned slots to JSON. Override to include reference resolution, evidence or warnings."""

        values = _PROJECTION_ADAPTER.dump_python(dict(row), mode="json")
        # The adapter retains nonfinite numbers for canonical JSON to refuse.
        canonical_json(values)
        return MappingProjection(values)

    def prepare_records(
        self, stream: SyncStream, records: Iterable[tuple[RecordLink | None, Mapping[str, Any] | None]],
    ) -> None:
        """Prepare native aggregate writes before any record in the application transaction.

        Each pair carries the partition's existing link and the incoming
        projection. A missing link is a new identity. No projection means
        withdrawal. Providers may pass an iterator, and the default needs
        no preparation.
        """

    def apply_record(
        self, values: Mapping[str, Any], *, link: RecordLink, owner: Any, config: BaseModel | None,
    ) -> Model:
        """Land the projected values idempotently through their target owner and return the linked model."""

        raise NotImplementedError

    def withdraw_record(self, link: RecordLink) -> None:
        """Withdraw this source's assertions while retaining the target identity."""

        link.withdraw_statements()
