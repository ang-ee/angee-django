"""A locally scoped, create-gated document for create-gate regression tests.

``ScopedDoc`` composes this test app's local ``ScopeScopedMixin``. The blank-on-
input ``scope`` FK defaults from the actor's sole direct scope membership and
the adjacent ``permissions.zed`` gates ``create`` on ``scope->member``. That arm
fail-closes unless the pre-save create gate evaluates against the defaulted
scope, so these models keep coverage on model-owned defaults before authorization
without depending on any framework-owned business scope.
"""

from __future__ import annotations

from typing import Any, cast

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import RegexValidator
from django.db import models, transaction
from rebac import RebacMixin, app_settings, current_actor, is_anonymous_actor, to_subject_ref
from rebac.models import active_relationship_model
from rebac.resources import model_resource_type

from angee.base.managers import AngeeManager
from angee.base.models.append_only import AppendOnlyModel, AppendOnlyQuerySet
from angee.base.models.audit import AuditMixin
from angee.base.models.base import AngeeDataModel
from angee.base.models.identity import instance_from_public_id
from angee.base.models.ownership import OwnerMixin
from angee.base.permissions import require_rebac_queryset
from angee.base.querysets import AngeeQuerySet
from angee.decisions.mixins import DecisionTargetMixin

SCOPE_MEMBER_RELATION = "direct_member"
"""Direct membership relation on the local ``scopedemo/scope`` test resource."""


class RetainedEvidenceQuerySet(AppendOnlyQuerySet["RetainedEvidence"], AngeeQuerySet["RetainedEvidence"]):
    """Compose append-only policy with the ordinary authorization chain."""


class RetainedEvidence(AppendOnlyModel, AuditMixin, models.Model):
    """Minimal audited row exercising the shared collection policy."""

    name = models.CharField(max_length=64)
    objects = models.Manager.from_queryset(RetainedEvidenceQuerySet)()

    class Meta:
        db_table = "test_append_only_evidence"


class ProposalTarget(DecisionTargetMixin, OwnerMixin, AngeeDataModel):
    """A declared decision-method owner without an update timestamp."""

    sqid_prefix = "ptg_"
    updated_at = None
    name = models.CharField(max_length=80)
    parent = models.ForeignKey("scopedemo.ProposalTarget", null=True, blank=True, on_delete=models.SET_NULL)
    locked_value = models.CharField(max_length=20, editable=False, default="fixed")
    confirmed = models.BooleanField(default=False)
    decision_methods = ("confirm", "requires_input", "adopt")
    decision_guards = {"adopt": "check_adopt"}

    def confirm(self):
        self.confirmed = True
        self.save(update_fields=["confirmed"])

    def requires_input(self, value):
        """An invalid declaration used to prove ask-time signature validation."""

    def adopt(self, parent):
        """Move under the named target. It does not ask its guard, so a test sees who does."""
        self.parent = instance_from_public_id(type(self), parent, queryset=type(self).system_queryset())
        self.save(update_fields=["parent"])

    def check_adopt(self, parent):
        """Refuse a caller who may not write the target named as the new parent."""
        writable = require_rebac_queryset(type(self), actor=current_actor()).with_action("write")
        if instance_from_public_id(type(self), parent, queryset=writable) is None:
            raise PermissionDenied("You may not put a target under that one.")

    class Meta:
        rebac_resource_type = "scopedemo/proposal_target"


class ScopeQuerySet(AngeeQuerySet[Any]):
    """Queryset vocabulary for local create-gate scopes."""


class ScopeManager(AngeeManager.from_queryset(ScopeQuerySet)):  # type: ignore[misc]
    """Manager for the test-local scope resource."""

    def direct_memberships_of(self, actor: Any) -> ScopeQuerySet:
        """Return scopes where ``actor`` has the direct test membership tuple."""

        subject = to_subject_ref(actor)
        id_attr = str(getattr(self.model._meta, "rebac_id_attr", None) or app_settings.REBAC_RESOURCE_ID_ATTR)
        scope_ids = list(
            active_relationship_model()
            .objects.filter(
                resource_type=model_resource_type(self.model),
                relation=SCOPE_MEMBER_RELATION,
                subject_type=subject.subject_type,
                subject_id=subject.subject_id,
                optional_subject_relation=subject.optional_relation,
            )
            .values_list("resource_id", flat=True)
        )
        scope_free = cast(
            ScopeQuerySet,
            self.get_queryset().system_context(reason="direct scopedemo membership is itself the authorization"),
        )
        return scope_free.filter(**{f"{id_attr}__in": scope_ids})


class Scope(AngeeDataModel):
    """A test-local REBAC scope with parent reach and direct membership."""

    sqid_prefix = "scp_"

    name = models.CharField(max_length=100)
    parent = models.ForeignKey(
        "scopedemo.Scope",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="children",
    )

    objects = ScopeManager()

    class Meta(AngeeDataModel.Meta):
        """Concrete test scope used by generic create-gate and zed tests."""

        abstract = False
        app_label = "scopedemo"
        db_table = "test_scopedemo_scope"
        rebac_resource_type = "scopedemo/scope"


class ScopeScopedMixin(models.Model):
    """Scope a test model's rows to one local ``Scope``."""

    scope = models.ForeignKey(
        "scopedemo.Scope",
        on_delete=models.PROTECT,
        related_name="+",
        blank=True,
    )

    class Meta:
        """Django model options for scope-only abstract inheritance."""

        abstract = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Default an unset ``scope`` from the acting user's sole membership."""

        if self.scope_id is None:
            self.scope = self._default_scope_from_membership()
        super().save(*args, **kwargs)

    def _default_scope_from_membership(self) -> Scope:
        """Return the acting user's sole direct scope, or raise naming ``scope``."""

        actor = current_actor()
        if actor is None or is_anonymous_actor(actor):
            raise ValidationError({"scope": "Select a scope: it cannot be defaulted for an unauthenticated actor."})
        scope_model = type(self)._meta.get_field("scope").related_model
        memberships = list(scope_model._default_manager.direct_memberships_of(actor)[:2])
        if len(memberships) == 1:
            return memberships[0]
        if not memberships:
            raise ValidationError(
                {"scope": "Select a scope: you are not a direct member of any scope to default from."}
            )
        raise ValidationError(
            {"scope": "Select a scope: you are a direct member of several, so it cannot be defaulted."}
        )


class ScopedDoc(ScopeScopedMixin, AngeeDataModel):
    """A locally scoped document whose ``create`` rides ``scope->member``.

    ``caption`` is a nullable text column a test policy may gate with ``read__caption``.
    """

    sqid_prefix = "scd_"

    title = models.CharField(max_length=200, blank=True, default="")
    caption = models.CharField(max_length=200, null=True, blank=True)

    class Meta(AngeeDataModel.Meta):
        """Concrete locally scoped, create-gated document for the gate tests."""

        abstract = False
        app_label = "scopedemo"
        db_table = "test_scopedemo_doc"
        rebac_resource_type = "scopedemo/doc"


class ScopedDocChild(ScopedDoc):
    """An MTI leaf whose write follows its stored parent."""

    class Meta:
        rebac_resource_type = "scopedemo/doc_child"


class FactoryDocQuerySet(AngeeQuerySet["FactoryDoc"]):
    """Keep a companion row in the same transaction as every document insert."""

    def insert(self, obj: FactoryDoc) -> FactoryDoc:
        """Persist the prepared document and its companion exactly once."""

        with transaction.atomic():
            obj = super().insert(obj)
            FactoryCompanion.objects.create(document=obj)
        return obj


class FactoryDoc(ScopeScopedMixin, AngeeDataModel):
    """A scoped document whose factory has a transactional companion invariant."""

    sqid_prefix = "fcd_"
    title = models.CharField(max_length=200)
    objects = AngeeManager.from_queryset(FactoryDocQuerySet)()

    class Meta(AngeeDataModel.Meta):
        abstract = False
        app_label = "scopedemo"
        rebac_resource_type = "scopedemo/factory_doc"


class FactoryCompanion(models.Model):
    """One row per factory invocation, so duplicate calls are observable."""

    document = models.ForeignKey(FactoryDoc, on_delete=models.CASCADE, related_name="companions")

    class Meta:
        app_label = "scopedemo"


class ProjectionDoc(AngeeDataModel):
    """A create policy depending on a forward-then-reverse candidate relation."""

    sqid_prefix = "pjd_"
    title = models.CharField(max_length=200)
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.CASCADE, related_name="children")

    class Meta(AngeeDataModel.Meta):
        abstract = False
        app_label = "scopedemo"
        rebac_resource_type = "scopedemo/projection_doc"


class SharedDoc(AngeeDataModel):
    """A candidate whose create permission reads its own sharing column."""

    sqid_prefix = "shd_"
    title = models.CharField(max_length=200)
    is_shared = models.BooleanField(default=False)

    class Meta(AngeeDataModel.Meta):
        abstract = False
        app_label = "scopedemo"
        rebac_resource_type = "scopedemo/shared_doc"


class ValidatedDoc(AngeeDataModel):
    """A row only a platform admin creates, whose own validation could cost or disclose something.

    ``title`` carries a validator that backtracks catastrophically on a run of
    ``a`` ended by any other character, ``code`` is unique, and a check
    constraint refuses a code equal to the title, so the GraphQL create tests
    can show that none of them runs, or answers, before the create is decided.
    """

    sqid_prefix = "vdd_"
    title = models.CharField(max_length=200, validators=[RegexValidator(r"^(a+)+$")])
    code = models.CharField(max_length=40, unique=True)

    class Meta(AngeeDataModel.Meta):
        abstract = False
        app_label = "scopedemo"
        rebac_resource_type = "scopedemo/validated_doc"
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(code=models.F("title")),
                name="scopedemo_validated_doc_code_differs_from_title",
            ),
        ]


class NativeAttachmentTarget(RebacMixin):
    """A plain REBAC library row, so file-attachment locks are covered without an Angee base."""

    class Meta:
        app_label = "scopedemo"
        rebac_resource_type = "scopedemo/native_attachment_target"
