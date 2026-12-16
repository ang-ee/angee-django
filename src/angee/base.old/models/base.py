"""Runtime model primitives shared by composed Angee applications."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import copy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, Self, TypeVar, cast

from django.core import checks
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured, ValidationError
from django.db import models, transaction
from django.dispatch import Signal
from django.utils.text import capfirst
from django_compose.models import Composable
from rebac import (
    RebacMixin,
    RelationshipTuple,
    SubjectRef,
    system_context,
    to_object_ref,
)
from rebac.actors import current_sudo_reason, is_sudo, to_subject_ref
from rebac.display import is_display_row
from rebac.errors import NoActorResolvedError, PermissionDenied
from rebac.field_visibility import redacted_fields
from rebac.managers import RebacManager
from rebac.models import active_relationship_model
from rebac.resources import model_resource_type, resource_id_attr
from rebac.schema import Schema
from rebac.schema.walker import find_permission

from angee.base.fields.ordering import FractionalRankField
from angee.base.grants import write_grants
from angee.base.locks import AdvisoryLock
from angee.base.managers import AngeeManager, AngeeUnscopedManager
from angee.base.models.identity import PublicIdentity, RecordRef, SqidMixin, instance_actor, public_id_of
from angee.base.models.inputs import InputExtensionsMixin
from angee.base.models.locks import RowLockMixin
from angee.base.models.merge_references import (
    MergeContractMixin,
    has_live_references,
    named_in_relationships,
    owned_reference_parts,
    references,
)
from angee.base.models.timestamps import TimestampMixin
from angee.base.models.transitions import StateTransitionsMixin
from angee.base.querysets import row_lock_paths
from angee.base.rebac_schema import declared_rebac_definition, effective_rebac_definition

if TYPE_CHECKING:
    from rebac import ObjectRef


record_access_granted = Signal()
"""A direct record relation was granted (instance, relation, subject, origin).

Receivers run inside the native relationship write transaction. The subject
is the normalized SubjectRef.
"""


record_access_revoked = Signal()
"""A direct record relation was revoked (instance, relation, subject, origin).

The subject is the normalized native SubjectRef. Receivers run synchronously
inside the relationship write transaction, including for an absent tuple.
"""


class RecordGrant(NamedTuple):
    """One relation on a record's share surface: the permission that manages it and the label people see.

    A ``rebac_grantable`` value is a bare permission or this pair, its label a
    message marked with ``gettext_noop``: ``{"reader": "share", "reviewer":
    RecordGrant("share", gettext_noop("Reviewer"))}``. The label is the
    source-language message. The composer renders it into the concrete model as a
    literal and the resource metadata emits it as declared, never translated at
    composition (:meth:`AngeeModel.record_access_label`); a lazy translation is
    refused, since rendering it would fix whatever language composed the host. A
    relation declared without a label is named after itself, as Django names a
    field without a ``verbose_name``.
    """

    permission: str
    label: str | None = None


@dataclass(frozen=True, slots=True)
class DirectRecordAccess:
    """One direct declared-relation tuple on a shareable record."""

    relation: str
    subject: SubjectRef


_ModelT = TypeVar("_ModelT", bound=models.Model)


class AngeeModel(
    InputExtensionsMixin,
    StateTransitionsMixin,
    MergeContractMixin,
    PublicIdentity,
    TimestampMixin,
    RebacMixin,
    Composable,
):
    """Abstract base model for Angee source and runtime models."""

    objects: ClassVar[RebacManager[Self]] = AngeeManager()
    """Default REBAC manager with Angee queryset conveniences."""

    _angee_base: ClassVar[models.Manager[Self]] = AngeeUnscopedManager()
    """Unfiltered tracked writes for Django's relation and base-manager paths."""

    reference_permissions: ClassVar[frozenset[str]] = frozenset()
    """Permissions trusted automation may use to cite this canonical record.

    An owner or composed donor opts in explicitly. This declares no grant and
    changes no ordinary read, child access, or write. Concrete children use
    their canonical parent's declaration. Ordinary read and write-shaped names
    cannot be reference-only permissions; ``angee.E058`` checks the declaration.
    """

    def advisory_lock(self, purpose: str) -> AdvisoryLock:
        """Name exclusive work on this record without reading it again."""

        return AdvisoryLock.for_record(type(self), self.pk, purpose)

    @classmethod
    def validate_reference_permissions(cls, permission: str | None = None, *, schema: Schema | None = None) -> None:
        """Require a reference-only permission allow-listed by the canonical owner.

        Runtime callers use effective policy, including overrides. Declaration
        checks supply the composed schema before a database is available.
        """
        allowed = cls.reference_permissions
        if not isinstance(allowed, frozenset) or not all(isinstance(name, str) for name in allowed):
            raise ValidationError(f"{cls._meta.label}.reference_permissions must be a frozenset of names.")
        for name in sorted(allowed) if permission is None else (permission,):
            if (not name or name == "read" or name.split("_", 1)[0] in {"write", "manage", "delete", "create"}
                    or name not in allowed):
                raise ValidationError(f"{cls._meta.label} does not allow reference permission {name!r}.")
            definition = effective_rebac_definition(cls, schema=schema)
            if definition is None or find_permission(definition, name) is None:
                raise ValidationError(f"{cls._meta.label} has no effective reference permission {name!r}.")

    def replace_lines(
        self,
        field: str,
        rows: Iterable[tuple[str | None, Mapping[str, Any]]],
        *,
        position_field: str = "position",
        replace: bool = True,
        permission: str = "write",
    ) -> None:
        """Make this row's owned lines match ``rows``, writing them as the requesting user.

        ``field`` names a reverse foreign key whose rows exist only as parts of
        this row. Each entry is ``(public id, values)``: a public id addresses a
        stored line to update, ``None`` creates one, and with ``replace`` every
        stored line no entry keeps is deleted; ``replace=False`` only adds and
        keeps the lines this row's own save provisioned. Values are native model
        values: a foreign key by primary key under its ``attname``, a
        many-to-many field as its complete related set, and a name no field owns
        as an input-extension value for the line's :meth:`apply_input_extensions`;
        :meth:`line_relation` refuses any other name before anything is written.

        Either mode requires ``permission`` on this row from the requester:
        ``write`` unless the caller names the admission that already covers the
        lines (a creation that just admitted this row passes ``create``); no
        mode implies it. The line writes then run elevated, authorized by
        that check, yet each still meets the line's own guards: ``full_clean``,
        its persisted :class:`RowLockMixin` lock (every removal is checked
        before any write) and its manager's ``create``. This row's lock
        serializes the desired set, and a :class:`FractionalRankField` position
        is staged first so a reorder never collides with itself.
        """

        desired = [(public_id, dict(values)) for public_id, values in rows]
        relation = type(self).line_relation(field, {name for _pid, values in desired for name in values})
        line_model = relation.related_model
        parent_link = relation.field
        self.require_access(permission)
        with transaction.atomic(), system_context(reason="base.replace_lines"):
            self.lock_subject()  # The row's own lock order: overrides take their domain locks first.
            lines = line_model._base_manager.filter(**{parent_link.name: self})
            existing = lines.in_bulk()
            by_public_id = {public_id_of(line): line for line in existing.values()}
            unknown = sorted({pid for pid, _values in desired if pid is not None and pid not in by_public_id})
            if unknown:
                raise ValidationError(
                    f"{line_model._meta.object_name} lines {unknown!r} are not part of "
                    f"{self._meta.object_name} {public_id_of(self)!r}; reload and retry."
                )
            kept = {by_public_id[pid].pk for pid, _values in desired if pid is not None}
            removed = sorted(set(existing) - kept) if replace else []
            for pk in removed:
                if isinstance(line := existing[pk], RowLockMixin):
                    line.validate_row_delete()
            if removed:
                # Removals free their unique values (a name) for the lines that follow.
                try:
                    lines.filter(pk__in=removed).delete()
                except (models.ProtectedError, models.RestrictedError) as error:
                    raise ValidationError(_line_removal_refusal(line_model, error)) from error
            try:
                position = line_model._meta.get_field(position_field)
            except FieldDoesNotExist:
                position = None
            if isinstance(position, FractionalRankField):
                moving = [
                    by_public_id[pid]
                    for pid, values in desired
                    if pid is not None
                    and values.get(position.name) is not None
                    and position.to_python(values[position.name]) != getattr(by_public_id[pid], position.attname)
                ]
                if moving:
                    # Immediate uniqueness forbids cyclic swaps: stage the moving
                    # lines on free ranks, then save their exact final values below.
                    temporary = position.get_temporary_ranks(
                        moving,
                        (values.get(position.name) for _pid, values in desired),
                    )
                    staged = [copy(line) for line in moving]
                    for line, rank in zip(staged, temporary, strict=True):
                        setattr(line, position.attname, rank)
                    lines.bulk_update(staged, [position.name])
            for pid, values in desired:
                extensions = (
                    line_model.pop_input_extensions(values) if issubclass(line_model, InputExtensionsMixin) else {}
                )
                if pid is not None:
                    line = by_public_id[pid]
                    previous = line.row_lock() if isinstance(line, RowLockMixin) else None
                    related = _assign_line_values(line, values)
                    if isinstance(line, RowLockMixin):
                        line.validate_row_lock(previous)
                    line.full_clean()
                    line.save()
                else:
                    values[parent_link.attname] = self.pk
                    candidate = line_model()
                    related = _assign_line_values(candidate, values)
                    if isinstance(candidate, RowLockMixin):
                        candidate.validate_row_lock(None)
                    candidate.full_clean()
                    # Created through the manager, so its factory invariants still apply.
                    line = line_model._default_manager.create(
                        **{name: value for name, value in values.items() if name not in dict(related)},
                    )
                for name, value in related:
                    if value is not None:
                        getattr(line, name).set(value)
                if extensions:
                    cast(InputExtensionsMixin, line).apply_input_extensions(**extensions)

    @classmethod
    def line_relation(cls, field: str, names: Iterable[str] = ()) -> models.ManyToOneRel:
        """Return the line relation ``field`` names, refusing what :meth:`replace_lines` cannot write.

        ``field`` must be a reverse foreign key. Each of ``names`` that names a
        field of the line must be a concrete column (by name or ``attname``) or
        a forward many-to-many; a reverse relation is refused, and a name no
        field owns is an input extension. Resource builders pass their declared
        line columns, so a bad declaration fails the build, not the first write.
        """

        relation = cls._meta.get_field(field)
        if not isinstance(relation, models.ManyToOneRel) or relation.one_to_one:
            raise ImproperlyConfigured(f"{cls._meta.label}.{field} is not a to-many line relation.")
        line_model = relation.related_model
        for name in names:
            try:
                column = line_model._meta.get_field(name)
            except FieldDoesNotExist:
                continue
            if not isinstance(column, models.ManyToManyField) and not (
                isinstance(column, models.Field) and column.concrete
            ):
                raise ImproperlyConfigured(f"{line_model._meta.label}.{name} is not a writable line column.")
        return relation

    def retained(self) -> bool:
        """Whether a live or historical reference, or a stored grant, names this row.

        This is evidence retention, distinct from a model's ``retains_merged``
        policy and an individual reference's ``retains`` predicate.
        """

        return named_in_relationships(self) or any(reference.retains(self) for reference in references(type(self)))

    def revert_removal(self, *, reason: str = "") -> None:
        """Remove an undone creation while preserving live references and grants.

        Native historical snapshots may outlive deleted targets. They retain a
        merge identity but do not prevent removal of its reverted creation.
        Replay removes owned parts in the same boundary before their parent.
        Any remaining part must block physical deletion, which would otherwise
        cascade beyond that boundary; source retirement keeps those rows stored.
        """

        if next(owned_reference_parts(self), None) is not None or has_live_references(self):
            raise ValidationError(f"{self._meta.label} {self.pk}: live references or grants prevent removal.")
        self.delete()

    rebac_grantable: Mapping[str, str | RecordGrant | tuple[str, str | None]] = {}
    """Direct relations clients may manage, mapped to their required permission and label.

    Models opt in explicitly, for example ``{"reader": "share"}``, or
    ``{"reviewer": RecordGrant("share", gettext_noop("Reviewer"))}`` to name the
    relation where people grant it (:class:`~angee.base.models.base.RecordGrant`);
    the composer renders a labelled grant as its plain ``(permission, label)`` pair.
    The composer carries the declaration onto the concrete runtime class and masks
    inherited declarations on materialized child models, so an undeclared model
    has no record-share surface.
    """

    class Meta:
        """Django model options for Angee's abstract model base."""

        abstract = True
        base_manager_name = "_angee_base"

    def delete_blocker(self, *, cascaded: bool = False) -> str | None:
        """Return a public-safe refusal to delete this row, or ``None`` when allowed.

        ``cascaded`` says where the row sits in the delete: ``False`` for a row the
        delete started from (an instance delete's own row, a queryset delete's
        rows), ``True`` for one it only reaches through a cascade. An override
        decides for both and requires a ``pre_delete`` receiver enforcing the same
        rule on instance, queryset and cascade deletes, passing
        ``cascaded=not starts_delete(instance, origin)``
        (:func:`angee.base.signals.starts_delete`); the delete preview judges its
        rows by the same rule (``DeletePreview``).
        """

        del cascaded
        return None

    def lock_for_delete(self, *, queryset: models.QuerySet[models.Model] | None = None) -> Self | None:
        """Lock and reload this target for deletion in the model's domain order.

        Call inside a transaction, after any caller-owned permission preflight.
        The default locks only this row (including its concrete parents) through
        ``lock_if_supported``; overrides acquire domain locks before delegating.
        Confirmed-delete callers and ``pre_delete`` receivers must share this hook.
        A supplied ``queryset`` preserves the caller's scope and actor binding;
        receivers omit it to use system rows. Return ``None`` if unavailable.
        """

        if queryset is None:
            return type(self).system_queryset(lock=("self",)).filter(pk=self.pk).first()
        target = queryset.select_for_update(of=row_lock_paths(queryset.model)).filter(pk=self.pk).first()
        if target is not None and not isinstance(target, type(self)):
            raise TypeError("A delete queryset must return rows of its target model.")
        return target

    def redacted_fields(self) -> frozenset[str]:
        """Return the fields hidden when this instance was projected by REBAC."""

        return redacted_fields(self)

    change_batch_targets: ClassVar[Callable[..., Iterable[models.Model]] | None] = None
    """An optional ``(instances, *, update_fields)`` classmethod that coalesces a ``bulk_updated`` batch.

    It returns the rows the batch's readers observe, which write observation
    publishes as full updates. ``None`` publishes the batch rows themselves as
    partial updates. Local observers that need the original batch receive it on
    ``bulk_updated``.
    """

    def change_read_resource(self) -> ObjectRef | None:
        """Return the object whose ``read`` governs this row's change events; ``None`` reads the row itself.

        A child or polymorphic edge whose visibility derives from another row
        names that row. It is captured while the row is live, so create, update
        and delete events share one authorization boundary. Like every change
        hook, it runs inside the writing transaction on each observed write.
        """

        return None

    def change_related_records(self) -> tuple[RecordRef, ...]:
        """Return the records whose authored reads this row's change invalidates; none by default.

        Adapters project the references one-to-one. A hook that also invalidates
        inherited views widens its references with ``RecordRef.inherited_views``.
        """

        return ()

    @property
    def record_display_label(self) -> str:
        """Return the public record label shared by references and presentation."""

        return str(self)

    @classmethod
    def _declared_grants(cls) -> dict[str, RecordGrant]:
        """Validate the record-share relations declared on this model itself.

        Each value is a permission name, or a ``(permission, label)`` pair such as a
        :class:`RecordGrant` or the composer's rendering of one, its label a message or ``None``.
        """

        raw = cls.__dict__.get("rebac_grantable", {})
        if not isinstance(raw, Mapping):
            raise ImproperlyConfigured(f"{cls._meta.label}.rebac_grantable must be a mapping.")
        declaration: dict[str, RecordGrant] = {}
        for relation, value in raw.items():
            if not isinstance(relation, str) or not relation:
                raise ImproperlyConfigured(
                    f"{cls._meta.label}.rebac_grantable relation names must be non-empty strings."
                )
            if isinstance(value, tuple) and len(value) == 2:
                grant = RecordGrant(*value)
            else:
                grant = RecordGrant(value)
            if not isinstance(grant.permission, str) or not grant.permission:
                raise ImproperlyConfigured(f"{cls._meta.label}.rebac_grantable[{relation!r}] must name a permission.")
            if grant.label is not None and (type(grant.label) is not str or not grant.label):
                raise ImproperlyConfigured(
                    f"{cls._meta.label}.rebac_grantable[{relation!r}] label must be a non-empty message "
                    "marked with gettext_noop."
                )
            declaration[relation] = grant
        return declaration

    @classmethod
    def get_rebac_grantable(cls) -> dict[str, str]:
        """Return and validate this model's declared record-share relations and their permissions."""

        return {relation: grant.permission for relation, grant in cls._declared_grants().items()}

    @classmethod
    def record_access_permission(cls, relation: str) -> str:
        """Return the permission required to manage one declared relation.

        An unknown relation is a hard error before any relationship tuple is
        constructed, making the share surface unable to mint undeclared tuples.
        """

        return cls._declared_grant(relation).permission

    @classmethod
    def record_access_label(cls, relation: str) -> str:
        """Return the label people see for one declared relation: its declared source-language message.

        It is never translated here, so the resource metadata emits the same label
        in every language. A relation declared without a label is named after itself
        (``free_busy`` is "Free busy"), as Django names a field without a ``verbose_name``.
        """

        label = cls._declared_grant(relation).label
        return label if label is not None else capfirst(relation.replace("_", " "))

    @classmethod
    def _declared_grant(cls, relation: str) -> RecordGrant:
        try:
            return cls._declared_grants()[relation]
        except KeyError as error:
            raise ValueError(f"{cls._meta.label} does not declare grantable relation {relation!r}.") from error

    def grant_record_access(
        self, relation: str, subject: models.Model | SubjectRef, *, origin: str = "base.record_access.grant",
        mark: str | None = None,
    ) -> None:
        """Idempotently grant ``subject`` one declared direct relation."""

        self.validate_record_access_target()
        self._grant_declared_record_access(
            type(self).record_access_permission, relation, subject, origin=origin, mark=mark,
        )

    def _grant_declared_record_access(
        self,
        permission_for: Callable[[str], str],
        relation: str,
        subject: models.Model | SubjectRef,
        *, origin: str = "base.record_access.grant",
        mark: str | None = None,
    ) -> None:
        """Grant through one model class's own record-share declaration."""

        permission = permission_for(relation)
        self.require_access(permission)
        self._write_declared_record_access(relation, subject, origin=origin, mark=mark)

    def system_grant_record_access(self, relation: str, subject: models.Model | SubjectRef) -> None:
        """Grant one declared direct relation for a framework flow its owner already authorized.

        Requires an explicit system scope. The ambient actor is not consulted, because the
        flow's own owner check (for example a bridge's ``write``) is the authorization;
        the relation must still be declared and the subject valid for it. The
        caller's system reason is the grant's audit origin.
        """

        if not is_sudo():
            raise PermissionDenied("A system record grant requires an explicit system scope.")
        self.validate_record_access_target()
        type(self).record_access_permission(relation)
        self._write_declared_record_access(
            relation, subject, origin=current_sudo_reason() or "base.record_access.system_grant",
        )

    def lock_for_record_access(self) -> Self:
        """Lock and reload this grant target in its owning domain's lock order.

        The write owner calls this inside its transaction. Contributors acquire
        prerequisite domain rows before delegating; validation itself stays a
        pure admission check usable by non-write callers.
        """

        return type(self).system_queryset(lock=("self",)).get(pk=self.pk)

    def _write_declared_record_access(
        self, relation: str, subject: models.Model | SubjectRef, *, origin: str = "base.record_access.grant",
        mark: str | None = None,
    ) -> None:
        """Keep fresh subject admission and the native relationship write under owner locks."""

        subject_ref = _relationship_subject(subject)
        with transaction.atomic():
            actor, elevated = self.effective_actor()
            target = self.lock_for_record_access()
            if elevated:
                target.sudo(reason="base.record_access.admitted")
            elif actor is not None:
                target.with_actor(actor)
            else:
                target.unsudo()
            target.validate_record_access_subject(relation, subject)
            write_grants(
                origin=origin,
                mark=mark,
                grants=[
                    RelationshipTuple(
                        resource=to_object_ref(target),
                        relation=relation,
                        subject=subject_ref,
                    )
                ],
            )
            record_access_granted.send(
                sender=type(target),
                instance=target,
                origin=origin,
                relation=relation,
                subject=subject_ref,
            )

    def revoke_record_access(
        self, relation: str, subject: models.Model | SubjectRef, *, origin: str = "base.record_access.revoke",
    ) -> None:
        """Idempotently revoke ``subject`` from one declared direct relation."""

        self.validate_record_access_target()
        self._revoke_declared_record_access(type(self).record_access_permission, relation, subject, origin=origin)

    def _revoke_declared_record_access(
        self,
        permission_for: Callable[[str], str],
        relation: str,
        subject: models.Model | SubjectRef,
        *, origin: str = "base.record_access.revoke",
    ) -> None:
        """Revoke through one model class's own record-share declaration."""

        permission = permission_for(relation)
        self.require_access(permission)
        self._delete_declared_record_access(relation, subject, origin=origin)

    def system_revoke_record_access(self, relation: str, subject: models.Model | SubjectRef) -> None:
        """Revoke a declared relation inside a framework flow's admitted system scope."""

        if not is_sudo():
            raise PermissionDenied("A system record revoke requires an explicit system scope.")
        self.validate_record_access_target()
        type(self).record_access_permission(relation)
        self._delete_declared_record_access(
            relation, subject, origin=current_sudo_reason() or "base.record_access.system_revoke",
        )

    def _delete_declared_record_access(
        self, relation: str, subject: models.Model | SubjectRef, *, origin: str = "base.record_access.revoke",
    ) -> None:
        """Delete the tuple and notify its lifecycle owners in the same transaction."""

        subject_ref = _relationship_subject(subject)
        with transaction.atomic():
            write_grants(
                origin=origin,
                revocations=[RelationshipTuple(
                    resource=to_object_ref(self),
                    relation=relation,
                    subject=subject_ref,
                )],
            )
            record_access_revoked.send(
                sender=type(self),
                instance=self,
                origin=origin,
                relation=relation,
                subject=subject_ref,
            )

    def direct_record_access(self, relations: Sequence[str] | None = None) -> tuple[DirectRecordAccess, ...]:
        """Return authorized direct tuples for this record's declared relations.

        This deliberately reads only stored relationship rows. It does not walk
        usersets, groups, roles, relation arrows, or effective permissions.
        ``relations`` narrows both authorization and rows to a caller-authorized
        subset of the declared share surface.
        """

        declaration, selected = self._declared_record_access(relations)
        self.validate_record_access_target()
        for permission in sorted({declaration[relation] for relation in selected}):
            self.require_access(permission)
        return self._stored_record_access(selected)

    def system_direct_record_access(self, relations: Sequence[str] | None = None) -> tuple[DirectRecordAccess, ...]:
        """Return the stored direct tuples for a framework flow its owner already authorized.

        The read counterpart of :meth:`system_grant_record_access`: it requires an
        explicit system scope and does not consult the ambient actor, because the
        flow's own policy (for example a drive's shape check) is the authorization.
        """

        if not is_sudo():
            raise PermissionDenied("A system record access read requires an explicit system scope.")
        _declaration, selected = self._declared_record_access(relations)
        self.validate_record_access_target()
        return self._stored_record_access(selected)

    def _declared_record_access(
        self,
        relations: Sequence[str] | None,
    ) -> tuple[Mapping[str, str], tuple[str, ...]]:
        """The model's share declaration and the requested subset of its relations."""

        declaration = type(self).get_rebac_grantable()
        if not declaration:
            raise ValueError(f"{type(self)._meta.label} declares no grantable relations.")
        selected = tuple(declaration) if relations is None else tuple(dict.fromkeys(relations))
        unknown = tuple(relation for relation in selected if relation not in declaration)
        if unknown:
            raise ValueError(f"{type(self)._meta.label} does not declare grantable relation {unknown[0]!r}.")
        return declaration, selected

    def _stored_record_access(self, selected: tuple[str, ...]) -> tuple[DirectRecordAccess, ...]:
        """Read the stored relationship rows of the selected declared relations."""

        resource = to_object_ref(self)
        rows = (
            active_relationship_model()
            .objects.filter(
                resource_type=resource.resource_type,
                resource_id=resource.resource_id,
                relation__in=tuple(sorted(selected)),
            )
            .order_by("relation", "subject_type", "subject_id", "optional_subject_relation")
        )
        return tuple(
            DirectRecordAccess(
                relation=str(row.relation),
                subject=SubjectRef.of(
                    str(row.subject_type),
                    str(row.subject_id),
                    str(row.optional_subject_relation),
                ),
            )
            for row in rows
        )

    def validate_record_access_target(self) -> None:
        """Validate model-owned constraints on the record that receives direct grants."""

        return None

    def validate_record_access_subject(self, relation: str, subject: models.Model | SubjectRef) -> None:
        """Validate the record's invariant before a grant, assignment, or admission.

        Overrides call ``super()`` first and raise
        :class:`angee.base.exceptions.RecordAccessSubjectRefused` to refuse a holder.
        The default accepts every subject. This hook decides no visibility and
        is never asked when revoking access or clearing ownership.
        """

        return None

    def require_access(self, permission: str, actor: Any = None) -> Any:
        """Authorize and return the explicit, pinned, or ambient actor, in that order.

        The resolved requester is retained as the instance binding. Missing actors
        are denied in every strict mode unless an explicit sudo scope is active.
        An explicit requester clears instance sudo. Otherwise native instance and
        ambient scope precedence applies, including admitted system scopes.
        Requester identity is retained even when enforcement is disabled.
        """

        if actor is None:
            actor, unscoped = self.effective_actor()
            if unscoped and (self.is_sudo() or is_sudo()):
                self.effective_actor(strict=True)  # Retain native instance-sudo auditing.
                return actor
            actor = instance_actor(self)
        if actor is None:
            raise PermissionDenied(f"Denied: {permission!r} requires an actor.")
        self.with_actor(actor)
        if not self.has_access(permission):
            target = self._meta.label if self._state.adding else to_object_ref(self)
            raise PermissionDenied(f"Denied: the current actor lacks {permission!r} on {target}.")
        return actor

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        """Run Django model checks plus Angee structural declaration checks."""

        errors = super().check(**kwargs)
        errors.extend(cls._check_rebac_pk_identity())
        errors.extend(cls._check_rebac_grantable())
        return errors

    @classmethod
    def _check_rebac_pk_identity(cls) -> list[checks.CheckMessage]:
        """Require table-backed Angee REBAC resources to use their primary key."""

        if not cls._meta.managed or model_resource_type(cls) is None:
            return []
        pk = cls._meta.pk
        pk_attname = pk.attname if pk is not None else "pk"
        if resource_id_attr(cls) in {"pk", pk_attname}:
            return []
        return [
            checks.Error(
                f"{cls._meta.label} must use its primary key as its REBAC identity; got {resource_id_attr(cls)!r}.",
                obj=cls,
                id="angee.E018",
            )
        ]

    @classmethod
    def _check_rebac_grantable(cls) -> list[checks.CheckMessage]:
        """Return system-check errors for invalid record-share declarations."""

        declaration = cls.get_rebac_grantable()
        if not declaration:
            return []

        resource_type = model_resource_type(cls)
        definition = declared_rebac_definition(cls)
        if definition is None:
            return [
                checks.Error(
                    f"{cls._meta.label}.rebac_grantable has no compiled zed definition for {resource_type!r}.",
                    obj=cls,
                    id="angee.E015",
                )
            ]

        relations = {relation.name: relation for relation in definition.relations}
        permissions = {permission.name for permission in definition.permissions}
        errors: list[checks.CheckMessage] = []
        for relation_name, permission_name in declaration.items():
            relation = relations.get(relation_name)
            if relation is None:
                errors.append(
                    checks.Error(
                        f"{cls._meta.label}.rebac_grantable relation {relation_name!r} "
                        f"is not defined on {resource_type!r}.",
                        obj=cls,
                        id="angee.E015",
                    )
                )
            elif relation.backing is not None:
                errors.append(
                    checks.Error(
                        f"{cls._meta.label}.rebac_grantable relation {relation_name!r} "
                        "must store direct tuples; backed relations cannot be granted.",
                        obj=cls,
                        id="angee.E016",
                    )
                )
            if permission_name not in permissions:
                errors.append(
                    checks.Error(
                        f"{cls._meta.label}.rebac_grantable permission {permission_name!r} "
                        f"is not defined on {resource_type!r}.",
                        obj=cls,
                        id="angee.E017",
                    )
                )
        return errors


class AngeeDataModel(SqidMixin, AngeeModel):
    """Abstract base for Angee rows that participate in public data contracts."""

    class Meta:
        """Django model options for Angee's public data model base."""

        abstract = True


def record_display_label(record: models.Model) -> str:
    """Ask an Angee record for its label, preserving Django's string fallback."""

    if is_display_row(record):
        reference = RecordRef.from_instance(record)
        return RecordRef.format_label(reference.model_label, reference.public_id)
    return record.record_display_label if isinstance(record, AngeeModel) else str(record)


def _relationship_subject(value: Any) -> SubjectRef:
    """Return one preflight relationship value as a REBAC subject reference."""

    if isinstance(value, SubjectRef):
        return value
    try:
        return to_subject_ref(value)
    except NoActorResolvedError:
        pass
    ref = to_object_ref(value)
    return SubjectRef.of(ref.resource_type, ref.resource_id)


def _assign_line_values(line: models.Model, values: Mapping[str, Any]) -> list[tuple[str, Any]]:
    """Set a line's column values natively; return its many-to-many sets, applied after the save."""

    related: list[tuple[str, Any]] = []
    for name, value in values.items():
        field = cast("models.Field[Any, Any]", line._meta.get_field(name))  # AngeeModel.line_relation admitted it.
        if isinstance(field, models.ManyToManyField):
            related.append((name, value))
        elif name == field.attname != field.name:
            setattr(line, name, value)
        else:
            field.save_form_data(line, value)
    return related


def _line_removal_refusal(
    line_model: type[models.Model],
    error: models.ProtectedError | models.RestrictedError,
) -> str:
    """Say which kinds of record still use removed lines, counted, never naming the rows."""

    blockers = error.protected_objects if isinstance(error, models.ProtectedError) else error.restricted_objects
    counts: dict[str, int] = {}
    for row in blockers:
        name = str(type(row)._meta.verbose_name_plural)
        counts[name] = counts.get(name, 0) + 1
    used_by = ", ".join(f"{count} {name}" for name, count in sorted(counts.items()))
    return (
        f"Some {line_model._meta.verbose_name_plural} cannot be removed: other records use them "
        f"({used_by}). Keep them, or remove what uses them first."
    )
