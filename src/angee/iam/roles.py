"""IAM permission-hub role and grant computations."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import Any, cast

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models, router, transaction
from django.db.models import Q, QuerySet, Subquery
from django.db.models.functions import Cast
from pydantic import BaseModel
from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    WildcardSubject,
    app_settings,
    check_new,
    current_evaluator,
    evaluator_scope,
    resolve_subjects,
    resource_id_attr,
    system_context,
    to_subject_ref,
    user_subject_type,
)
from rebac import backend as rebac_backend
from rebac.clock import application_now
from rebac.models import active_relationship_model
from rebac.models.relationship import (
    Relationship,
    RelationshipQuerySet,
    RelationshipRegistry,
    RelationshipRegistryQuerySet,
)
from rebac.resources import model_for_resource_type, model_resource_type, stores_rows
from rebac.roles import ROLE_INCLUDES_RELATION, ROLE_RELATION, ROLE_TYPE_SUFFIX, is_role_type
from rebac.schema import (
    Definition,
    Schema,
    named_object_refs,
    permission_object_sources,
    permission_sources,
    permissions_reaching_relation,
    relation_is_writable,
)

from angee.base.grants import write_grants
from angee.base.identity import canonical_subject_ref, public_subject_ref
from angee.base.models.identity import public_id_for
from angee.base.permissions import require_rebac_queryset
from angee.iam.identity import group_subject_type, user_label

IAM_OVERVIEW_DEFAULT_PEEK_LIMIT = 6
IAM_OVERVIEW_MAX_PEEK_LIMIT = 100
PERMISSION_HUB_LIST_CAP = 1000
PRINCIPAL_GRANT_PAGE_SIZE = 50
PRIVILEGED_PERMISSION_NAMES = frozenset({"manage", "create", "write", "delete"})
PROTECTED_ACCOUNTS = ObjectRef("iam/protected", "main")
"""IAM's Zed set of elevated accounts; consumers union their elevated roles into its ``member``."""


def platform_admin_role() -> ObjectRef | None:
    """Return the configured platform-admin role object, if any."""

    role = app_settings.REBAC_UNIVERSAL_ADMIN_ROLE
    return ObjectRef.parse(role) if role else None


def platform_admin_holders() -> frozenset[str] | None:
    """Return the user ids that are effective members of the platform-admin role; ``None`` when every user is.

    These are exactly the users ``subject_has_role`` admits to the role, whoever
    the ambient actor is. Empty when no platform-admin role is configured.
    """

    role = platform_admin_role()
    return _user_holders(role, ROLE_RELATION) if role is not None else frozenset()


def protected_account_holders() -> frozenset[str] | None:
    """Return the user ids reaching ``iam/protected:main#member``; ``None`` when every user does."""

    return _user_holders(PROTECTED_ACCOUNTS, "member")


def member_only_roles() -> tuple[tuple[ObjectRef, str], ...]:
    """IAM's mandatory platform role plus the composed user's additional role scopes."""

    role = platform_admin_role()
    mandatory = ((role, ROLE_RELATION),) if role is not None else ()
    return (*mandatory, *get_user_model().extra_member_only_roles())


def require_guest_eligible(user_ids: Iterable[Any]) -> None:
    """Refuse demotion or a grant that leaves a guest holding a member-only role.

    Native permission checks own effective reach, including group membership and
    included roles. A fresh evaluator observes the just-written tuples.
    """

    ids = {str(pk) for pk in user_ids}
    if not ids:
        return
    with evaluator_scope():
        for role, permission in member_only_roles():
            for user_id in sorted(ids):
                if rebac_backend().check_access(
                    subject=SubjectRef.of(user_subject_type(), user_id), resource=role, action=permission,
                ).allowed:
                    raise ValidationError({
                        "audience": f"A guest cannot hold {role}#{permission}; account id: {user_id}.",
                    })


@contextmanager
def guard_guest_grants(grants: tuple[RelationshipTuple, ...], *, using: str) -> Iterator[None]:
    """Lock only affected subjects, then check their guest members' resulting reach.

    A direct user subject locks that account even while it is a member, serializing
    with demotion. A group or included-role subject uses native subject lookup and
    locks only its guests. Unrelated inconsistent guests never block this write.
    Revocation alone cannot add membership in these positive role scopes.

    The lock is ``FOR NO KEY UPDATE``: it still waits for an audience change, a
    deletion and another grant write on the account, but not for the ``FOR KEY
    SHARE`` that foreign-key checks take on every row naming that account, so a
    principal that receives many grants does not hold up rows it created.
    """

    scopes = {resource for resource, _permission in member_only_roles()}
    user_type = user_subject_type()
    direct: set[str] = set()
    inherited: set[str] = set()
    for grant in grants:
        if not (
            grant.resource in scopes
            or grant.relation in {ROLE_RELATION, ROLE_INCLUDES_RELATION}
            and (is_role_type(grant.resource.resource_type) or grant.resource.resource_type == group_subject_type())
        ):
            continue
        subject = grant.subject
        if subject.subject_type == user_type and subject.subject_id != "*":
            direct.add(subject.subject_id)
        elif is_role_type(subject.subject_type) or subject.subject_type == group_subject_type():
            holders = _user_holders(
                subject.object, subject.optional_relation or ROLE_RELATION,
            )
            if holders is None:
                raise ValidationError("Member-only role grants require named account subjects.")
            inherited.update(holders)
    if not direct and not inherited:
        yield
        return
    model = get_user_model()
    if router.db_for_write(model) != using:
        raise ImproperlyConfigured("Account and grant writes must use the same database for the audience guard.")
    users = model._base_manager.using(using).filter(
        Q(pk__in=direct) | Q(pk__in=inherited, audience="guest"),
    ).order_by("pk").select_for_update(no_key=True).values_list("pk", "audience")
    guests = [pk for pk, audience in users if audience == "guest"]
    yield
    require_guest_eligible(guests)


def _user_holders(resource: ObjectRef, action: str) -> frozenset[str] | None:
    """Return the user ids REBAC's subject lookup finds for ``resource#action``; ``None`` for the wildcard.

    The lookup follows every declared path — direct and group-held grants, role
    hierarchies and live roster relations — so an elevated role is declared once
    in Zed and its holders are never mirrored or re-derived here.
    """

    holders: set[str] = set()
    for subject in rebac_backend().lookup_subjects(
        resource=resource,
        action=action,
        subject_type=user_subject_type(),
    ):
        if isinstance(subject, WildcardSubject) or subject.subject_id == "*":
            return None
        holders.add(subject.subject_id)
    return frozenset(holders)


def subject_has_role(subject: SubjectRef | None, role: ObjectRef) -> bool:
    """Return whether the subject is an effective member of the role."""

    return subject is not None and bool(
        rebac_backend()
        .check_access(
            subject=subject,
            action=ROLE_RELATION,
            resource=role,
        )
        .allowed
    )


def subject_permitted(subject: SubjectRef | None, refs: Iterable[str]) -> list[str]:
    """Return the ``<app_label.ModelName>#<permission>`` refs ``subject`` holds at type level.

    Each ref is the engine's create-path evaluation (``rebac.check_new``) of the
    permission on a candidate row with no proposed relationships, so only role-
    and const-backed arms, the administrator set among them, can hold: an arm
    that depends on the row is false here. The web shell reads this to leave out
    what a person cannot use; querysets, row permissions and field gates still
    decide. Refs are checked together in one evaluator scope and returned once
    each, in request order. Every ref is validated first, so an unknown model or
    permission raises ``ValueError`` whoever asks; without a subject none is held.
    """

    targets = {ref: _permission_target(ref) for ref in dict.fromkeys(refs)}
    if subject is None:
        return []
    with ExitStack() as stack:
        if current_evaluator() is None:
            stack.enter_context(evaluator_scope())
        return [
            ref
            for ref, (resource_type, permission) in targets.items()
            if check_new(subject=subject, action=permission, resource_type=resource_type).allowed
        ]


def _permission_target(ref: str) -> tuple[str, str]:
    """Resolve one ``<app_label.ModelName>#<permission>`` ref to its REBAC resource type and permission."""

    label, _, permission = ref.partition("#")
    try:
        resource_type = model_resource_type(apps.get_model(label))
    except LookupError, ValueError:
        resource_type = None
    if resource_type is None:
        raise ValueError(f'Unknown model in "{ref}": expected "<app_label.ModelName>#<permission>" on a REBAC model.')
    if rebac_backend().schema().get_permission(resource_type, permission) is None:
        raise ValueError(f'Unknown permission in "{ref}": {resource_type} declares no permission "{permission}".')
    return resource_type, permission


class IAMRoleRow(BaseModel):
    """Canonical IAM role row derived from schema names and retained tuples."""

    id: str
    role_id: str
    namespace: str
    label: str
    declared: bool
    grantable: bool

    @classmethod
    def from_refs(
        cls,
        refs: Iterable[ObjectRef],
        *,
        schema: Schema,
        declared_refs: frozenset[ObjectRef],
    ) -> list[IAMRoleRow]:
        """Return distinct roles from native object references."""

        roles: dict[tuple[str, str], IAMRoleRow] = {}
        for ref in refs:
            key = (str(ref.resource_type), str(ref.resource_id))
            if key in roles:
                continue
            roles[key] = cls(
                id=role_ref(*key),
                role_id=key[1],
                namespace=role_namespace(key[0]),
                label=role_label(key[1]),
                declared=ref in declared_refs,
                grantable=ref in declared_refs and relation_is_writable(schema, resource=ref, relation=ROLE_RELATION),
            )
        return sorted(roles.values(), key=lambda role: (role.namespace, role.role_id))


class IAMGrantRow(BaseModel):
    """Canonical computed role grant retaining exact native subject identity."""

    id: str
    subject: str
    subject_id: str
    subject_type: str
    subject_relation: str
    subject_label: str
    role: str
    role_name: str
    namespace: str
    caveat_name: str

    @classmethod
    def from_relationships(
        cls,
        rows: QuerySet[Any],
    ) -> list[IAMGrantRow]:
        """Project direct user and group-set role grants with batched labels."""

        materialized = list(rows)
        subjects = [
            SubjectRef.of(
                str(row.subject_type),
                str(row.subject_id),
                str(row.optional_subject_relation),
            )
            for row in materialized
        ]
        labels = {subject: str(instance) for subject, instance in resolve_subjects(subjects).items()}
        grants: list[IAMGrantRow] = []
        for row, subject in zip(materialized, subjects, strict=True):
            resource_type = str(row.resource_type)
            resource_id = str(row.resource_id)
            subject_type = str(row.subject_type)
            subject_id = str(row.subject_id)
            role = role_ref(resource_type, resource_id)
            public_subject = public_subject_ref(subject)
            grants.append(
                cls(
                    id=grant_public_id(
                        resource_type=resource_type,
                        resource_id=resource_id,
                        subject_type=subject_type,
                        subject_id=subject_id,
                        optional_subject_relation=str(row.optional_subject_relation),
                        caveat_name=str(row.caveat_name),
                    ),
                    subject=str(public_subject),
                    subject_id=public_subject.subject_id,
                    subject_type=subject_type,
                    subject_relation=subject.optional_relation,
                    subject_label=labels.get(subject) or str(public_subject),
                    role=role,
                    role_name=resource_id,
                    namespace=role_namespace(resource_type),
                    caveat_name=str(row.caveat_name),
                )
            )
        return grants


class IAMGroupMemberRow(BaseModel):
    """One direct membership tuple on an IAM group."""

    id: str
    subject: str
    subject_type: str
    subject_id: str
    label: str
    caveat_name: str


class IAMGroupBindingRow(BaseModel):
    """One tuple whose subject is an IAM group's member set."""

    id: str
    resource: str
    resource_type: str
    resource_id: str
    relation: str
    caveat_name: str
    target_model: str | None
    target_id: str | None


class IAMPrincipalRoleRow(BaseModel):
    """One role held directly or through a principal group/role hierarchy."""

    id: str
    role: str
    role_name: str
    namespace: str
    source: str
    source_label: str
    direct: bool


class IAMPrincipalGrantRow(BaseModel):
    """One explicit non-role binding that contributes access to a principal."""

    id: str
    resource: str
    resource_type: str
    resource_id: str
    relation: str
    source: str
    source_label: str
    direct: bool
    caveat_name: str
    target_model: str | None
    target_id: str | None


class IAMPrincipalPermissionRow(BaseModel):
    """One permission path reached by a role or explicit relationship grant."""

    id: str
    resource: str
    resource_type: str
    resource_id: str
    permission: str
    source: str
    direct: bool
    caveat_name: str
    target_model: str | None
    target_id: str | None


@dataclass(frozen=True, slots=True)
class PrincipalAccessInfo:
    """Administrative access projection for one concrete principal subject."""

    subject: str
    roles: list[IAMPrincipalRoleRow]
    grants: list[IAMPrincipalGrantRow]
    permissions: list[IAMPrincipalPermissionRow]


@dataclass(frozen=True, slots=True)
class PrincipalGrantPage:
    """A page of visible, stored record-grant evidence for a principal."""

    grants: list[IAMPrincipalGrantRow]
    next_offset: int | None


@dataclass(frozen=True, slots=True)
class _BindingEvidence:
    """A stored binding and whether it names the inspected subject directly."""

    row: Any
    direct: bool


@dataclass(frozen=True, slots=True)
class OverviewNamespaceInfo:
    """Namespace aggregate shown by the IAM overview."""

    namespace: str
    role_count: int
    grant_count: int


@dataclass(frozen=True, slots=True)
class OverviewInfo:
    """IAM dashboard facts computed by the IAM role owner."""

    user_count: int
    role_count: int
    grant_count: int
    relationship_count: int
    privileged_grant_count: int
    unassigned_user_count: int
    namespaces: list[OverviewNamespaceInfo]
    privileged_grants: list[IAMGrantRow]
    unassigned_users: list[Any]

    @classmethod
    def build(
        cls,
        peek_limit: int,
    ) -> OverviewInfo:
        """Return IAM dashboard facts independent of paginated list rows."""

        peek_limit = clamped_peek_limit(peek_limit)
        with system_context(reason="iam.roles.overview"):
            role_rows = permission_hub_roles(limit=None)
            grant_rows = permission_hub_grant_rows(limit=None)
            privileged_rows = _privileged_grant_rows(grant_rows)
            users = get_user_model()._default_manager.all()
            unassigned_queryset = users.without_direct_roles(
                grant_rows,
                schema_role_resource_types(),
            ).ordered_users()
            return cls(
                user_count=users.count(),
                role_count=len(role_rows),
                grant_count=grant_rows.count(),
                relationship_count=relationship_rows(limit=None).count(),
                privileged_grant_count=privileged_rows.count(),
                unassigned_user_count=unassigned_queryset.count(),
                namespaces=overview_namespaces(role_rows, grant_rows),
                privileged_grants=IAMGrantRow.from_relationships(privileged_rows[:peek_limit]),
                unassigned_users=list(unassigned_queryset[:peek_limit]),
            )


def role_namespace(resource_type: str) -> str:
    """Return the namespace portion of a role resource type."""

    return resource_type.removesuffix(ROLE_TYPE_SUFFIX)


def role_label(role_id: str) -> str:
    """Return a display label for a role id."""

    return role_id.replace("_", " ").replace("-", " ").title()


def role_ref(resource_type: str, resource_id: str) -> str:
    """Return the canonical role object ref string."""

    return f"{resource_type}:{resource_id}"


def grant_public_id(
    *,
    resource_type: str,
    resource_id: str,
    subject_type: str,
    subject_id: str,
    relation: str = ROLE_RELATION,
    optional_subject_relation: str = "",
    caveat_name: str = "",
) -> str:
    """Return a stable public ID for one native role-membership tuple.

    The historical uncaveated direct-user spelling remains stable. Tuple shapes
    requiring extra identity use a versioned, unambiguous encoding of the native
    relationship key.
    """

    subject_ref = f"{subject_type}:{subject_id}"
    role = role_ref(resource_type, resource_id)
    if relation == ROLE_RELATION and not optional_subject_relation and not caveat_name:
        return f"{subject_ref}:{role}"
    key = (resource_type, resource_id, relation, subject_type, subject_id, optional_subject_relation, caveat_name)
    encoded = base64.urlsafe_b64encode(json.dumps(key, separators=(",", ":")).encode()).decode().rstrip("=")
    return f"grant_v1_{encoded}"


def validate_role(value: str, *, grantable: bool = False) -> ObjectRef:
    """Return ``value`` as a role ref, optionally requiring a writable member relation."""

    role = ObjectRef.parse(value)
    if not is_role_type(role.resource_type):
        raise ValueError("Role must use '<namespace>/role:<id>' format.")
    if grantable:
        schema = rebac_backend().schema()
        if role not in declared_role_refs(schema) or not relation_is_writable(
            schema,
            resource=role,
            relation=ROLE_RELATION,
        ):
            raise ValueError(f"Role {value!r} does not accept direct membership grants.")
    return role


def validate_subject(
    value: str,
    *,
    require_existing: bool = True,
) -> SubjectRef:
    """Return a concrete supported IAM subject for a new membership grant."""

    subject = canonical_subject_ref(value)
    expected_relation = "" if subject.subject_type == user_subject_type() else "member"
    supported = subject.subject_type in {user_subject_type(), group_subject_type()}
    if not supported or subject.optional_relation != expected_relation:
        raise ValueError(
            f"Subject must be canonical '{user_subject_type()}:<id>' or '{group_subject_type()}:<id>#member'."
        )
    if require_existing and subject not in resolve_subjects((subject,)):
        raise ValueError(f"Subject {value!r} was not found.")
    return subject


def assignment_subject_labels(subjects: Iterable[str], *, actor: Any) -> dict[str, str]:
    """Label stored IAM subjects through readable rows, independently of offerings."""
    references: dict[str, SubjectRef] = {}
    for value in subjects:
        try:
            references[value] = validate_subject(value, require_existing=False)
        except ValueError:
            continue
    labels: dict[SubjectRef, str] = {}
    for subject_type in sorted({ref.subject_type for ref in references.values()}):
        model = model_for_resource_type(subject_type)
        if model is None:
            continue
        ids = {ref.subject_id for ref in references.values() if ref.subject_type == subject_type}
        for row in model.objects.with_actor(actor).with_action("read").filter(pk__in=ids):
            labels[to_subject_ref(row)] = user_label(row) if subject_type == user_subject_type() else str(row)
    return {value: labels[ref] for value, ref in references.items() if ref in labels}


def grant_role(
    *,
    subject: str,
    role: str,
    caveat_name: str = "",
    caveat_context: dict[str, Any] | None = None,
) -> None:
    """Grant one declared role to one existing supported IAM subject."""

    with transaction.atomic():
        write_grants(origin="iam.role.grant", grants=[RelationshipTuple(
            subject=validate_subject(subject),
            resource=validate_role(role, grantable=True),
            relation=ROLE_RELATION,
            caveat_name=caveat_name,
            caveat_context=dict(caveat_context or {}),
        )])


def revoke_role(*, subject: str, role: str, caveat_name: str = "") -> bool:
    """Revoke an exact role tuple while allowing stale subject and role ids."""

    with transaction.atomic():
        return bool(
            write_grants(origin="iam.role.revoke", revocations=[RelationshipTuple(
                subject=validate_subject(subject, require_existing=False),
                resource=validate_role(role),
                relation=ROLE_RELATION,
                caveat_name=caveat_name,
            )])
        )


def relationship_rows(limit: int | None = PERMISSION_HUB_LIST_CAP) -> QuerySet[Any]:
    """Return active relationship rows in stable order."""

    relationship_model = active_relationship_model()
    rows = relationship_model.objects.order_by_resource()
    if limit is not None:
        rows = relationship_model.objects.filter(pk__in=Subquery(rows.values("pk")[:limit])).order_by_resource()
    return cast(QuerySet[Any], rows)


def permission_hub_roles(limit: int | None = PERMISSION_HUB_LIST_CAP) -> list[IAMRoleRow]:
    """Include retained undeclared grants so administrators can inspect and revoke them."""

    schema = rebac_backend().schema()
    declared = declared_role_refs(schema)
    refs = set(declared)
    refs.update(ObjectRef(str(row.resource_type), str(row.resource_id)) for row in permission_hub_role_rows(limit=None))
    rows = IAMRoleRow.from_refs(refs, schema=schema, declared_refs=declared)
    return rows if limit is None else rows[:limit]


def declared_role_refs(schema: Schema | None = None) -> frozenset[ObjectRef]:
    """Return role objects named by the installed permission schema."""

    schema = schema or rebac_backend().schema()
    refs: set[ObjectRef] = set()
    for resource_type in schema_role_resource_types():
        refs.update(named_object_refs(schema, object_type=resource_type))
    return frozenset(refs)


def permission_hub_role_rows(limit: int | None = PERMISSION_HUB_LIST_CAP) -> QuerySet[Any]:
    """Return relationship rows whose resource type is a declared role type."""

    rows = active_relationship_model().objects.filter(resource_type__in=schema_role_resource_types())
    rows = rows.order_by_resource()
    if limit is not None:
        rows = rows[:limit]
    return cast(QuerySet[Any], rows)


def permission_hub_grants(
    *,
    limit: int | None = PERMISSION_HUB_LIST_CAP,
) -> list[IAMGrantRow]:
    """Return direct user and group-set role grants with labels batched."""

    return IAMGrantRow.from_relationships(permission_hub_grant_rows(limit=limit))


def permission_hub_grant_rows(
    limit: int | None = PERMISSION_HUB_LIST_CAP,
) -> RelationshipQuerySet | RelationshipRegistryQuerySet:
    """Return supported direct role-grant rows in stable order."""

    manager = active_relationship_model().objects
    users = manager.filter(
        resource_type__in=schema_role_resource_types(),
        relation=ROLE_RELATION,
        subject_type=user_subject_type(),
        optional_subject_relation="",
    )
    groups = manager.filter(
        resource_type__in=schema_role_resource_types(),
        relation=ROLE_RELATION,
        subject_type=group_subject_type(),
        optional_subject_relation="member",
    )
    rows = users | groups
    rows = rows.order_by_resource()
    if limit is not None:
        rows = rows[:limit]
    return rows


def group_members(group: Any) -> list[IAMGroupMemberRow]:
    """Project a group's direct members without computing effective permissions."""

    rows = list(group.member_rows()[:PERMISSION_HUB_LIST_CAP])
    subjects = [
        SubjectRef.of(str(row.subject_type), str(row.subject_id), str(row.optional_subject_relation)) for row in rows
    ]
    labels = {subject: str(instance) for subject, instance in resolve_subjects(subjects).items()}
    members: list[IAMGroupMemberRow] = []
    for row, subject in zip(rows, subjects, strict=True):
        public_subject = public_subject_ref(subject)
        members.append(
            IAMGroupMemberRow(
                id=grant_public_id(
                    resource_type=str(row.resource_type),
                    resource_id=str(row.resource_id),
                    subject_type=subject.subject_type,
                    subject_id=subject.subject_id,
                    optional_subject_relation=subject.optional_relation,
                    caveat_name=str(row.caveat_name),
                ),
                subject=str(public_subject),
                subject_type=subject.subject_type,
                subject_id=public_subject.subject_id,
                label=labels.get(subject) or str(public_subject),
                caveat_name=str(row.caveat_name),
            )
        )
    return members


def group_bindings(group: Any) -> list[IAMGroupBindingRow]:
    """Project tuples bound directly to a group's member subject set."""

    subject = to_subject_ref(group)
    rows = list(group.binding_rows()[:PERMISSION_HUB_LIST_CAP])
    targets = _binding_targets(rows)
    result: list[IAMGroupBindingRow] = []
    for row in rows:
        resource_type = str(row.resource_type)
        resource_id = str(row.resource_id)
        target_model, target_id = targets[(resource_type, resource_id)]
        public_resource = public_subject_ref(SubjectRef.of(resource_type, resource_id))
        result.append(
            IAMGroupBindingRow(
                id=grant_public_id(
                    resource_type=resource_type,
                    resource_id=resource_id,
                    subject_type=subject.subject_type,
                    subject_id=subject.subject_id,
                    optional_subject_relation=subject.optional_relation,
                    caveat_name=str(row.caveat_name),
                    relation=str(row.relation),
                ),
                resource=str(public_resource),
                resource_type=resource_type,
                resource_id=public_resource.subject_id,
                relation=str(row.relation),
                caveat_name=str(row.caveat_name),
                target_model=target_model,
                target_id=target_id,
            )
        )
    return result


def principal_access(subject: SubjectRef) -> PrincipalAccessInfo:
    """Return roles, explicit grants, and permission paths for ``subject``.

    The relationship store owns explicit and role-hierarchy evidence. Permission
    rows are schema reachability paths, not context-free authorization verdicts:
    caveats and intersections remain visible through their source grant rather
    than being guessed here.
    """

    schema = rebac_backend().schema()
    evidence = _principal_binding_evidence(subject)
    roles = _principal_roles(evidence, schema=schema)
    grants = sorted(
        _principal_grants(evidence), key=lambda row: (row.resource_type, row.resource_id, row.relation, row.source),
    )
    permissions = _principal_permissions(grants, roles, schema=schema)
    return PrincipalAccessInfo(
        subject=str(public_subject_ref(subject)),
        roles=roles,
        grants=grants,
        permissions=permissions,
    )


def principal_record_grants(subject: SubjectRef, *, viewer: models.Model, offset: int = 0) -> PrincipalGrantPage:
    """Page live direct and direct-group record bindings visible to the viewer.

    The caller authorizes inspecting the principal. Only model-backed targets
    and source groups the viewer can read contribute rows or page boundaries.
    This is stored evidence; policy-derived and nested-group access are outside
    its scope.
    """

    offset = max(0, offset)
    live = Q(expires_at__isnull=True) | Q(expires_at__gt=application_now())
    direct = _principal_direct_bindings(subject).filter(live)
    inherited = _principal_group_bindings(subject, direct, viewer=viewer).filter(live)
    # Both branches use the same configured relationship store.
    combined = cast(QuerySet[Any], direct) | inherited
    rows = cast(RelationshipQuerySet | RelationshipRegistryQuerySet, combined)
    resource_types = rows.wire_projection().order_by("resource_type").values_list("resource_type", flat=True).distinct()
    policy = rebac_backend().schema()
    visible = Q(pk__in=[])
    for resource_type in resource_types:
        model = model_for_resource_type(resource_type)
        if (
            model is not None
            and stores_rows(model)
            and not is_role_type(resource_type)
            and policy.get_permission(resource_type, "read") is not None
        ):
            visible |= Q(resource_type=resource_type, resource_id__in=_visible_binding_ids(model, viewer))

    page_size = PRINCIPAL_GRANT_PAGE_SIZE
    page: list[Relationship | RelationshipRegistry] = list(
        rows.filter(visible).order_by_resource()[offset : offset + page_size + 1],
    )
    evidence = [
        _BindingEvidence(row=row, direct=row.subject_type == subject.subject_type)
        for row in page[:page_size]
    ]
    return PrincipalGrantPage(
        grants=_principal_grants(evidence, viewer=viewer),
        next_offset=offset + page_size if len(page) > page_size else None,
    )


def _principal_direct_bindings(subject: SubjectRef) -> RelationshipQuerySet | RelationshipRegistryQuerySet:
    """Select native bindings naming this exact subject."""

    return active_relationship_model().objects.for_subject(
        subject.subject_type, subject.subject_id, subject.optional_relation,
    )


def _principal_group_bindings(
    subject: SubjectRef,
    direct: RelationshipQuerySet | RelationshipRegistryQuerySet,
    *,
    viewer: models.Model | None = None,
) -> RelationshipQuerySet | RelationshipRegistryQuerySet:
    """Select bindings inherited through the direct memberships in this scope."""

    rows = active_relationship_model().objects.all()
    if subject.subject_type != user_subject_type() or subject.optional_relation:
        return rows.none()

    group_type = group_subject_type()
    memberships = rows.filter(
        pk__in=Subquery(direct.values("pk")), resource_type=group_type, relation=ROLE_RELATION,
    )
    if viewer is not None:
        memberships = memberships.filter(
            resource_id__in=_visible_binding_ids(apps.get_model("iam", "Group"), viewer),
        )
    return rows.filter(
        subject_type=group_type,
        subject_id__in=Subquery(memberships.order_by().values("resource_id")),
        optional_subject_relation=ROLE_RELATION,
    )


def _visible_binding_ids(model: type[models.Model], viewer: models.Model) -> Subquery:
    """Project a model's native REBAC identities through the exact Read scope."""

    scoped = require_rebac_queryset(model, actor=viewer).with_action("read").scoped()
    return Subquery(scoped.order_by().annotate(
        binding_id=Cast(resource_id_attr(model), output_field=models.CharField()),
    ).values("binding_id"))


def _principal_binding_evidence(subject: SubjectRef) -> list[_BindingEvidence]:
    """Return the administrative report's bounded direct and direct-group evidence."""

    direct = _principal_direct_bindings(subject).order_by_resource()[:PERMISSION_HUB_LIST_CAP]
    evidence = [_BindingEvidence(row=row, direct=True) for row in direct]
    remaining = PERMISSION_HUB_LIST_CAP - len(evidence)
    if remaining:
        inherited = _principal_group_bindings(subject, direct).order_by_resource()[:remaining]
        evidence.extend(_BindingEvidence(row=row, direct=False) for row in inherited)
    return evidence


def _principal_roles(
    evidence: list[_BindingEvidence],
    *,
    schema: Schema,
) -> list[IAMPrincipalRoleRow]:
    """Return every stored or implied role, retaining its nearest source."""

    role_evidence: dict[ObjectRef, list[_BindingEvidence]] = {}
    for item in evidence:
        row = item.row
        if is_role_type(str(row.resource_type)) and str(row.relation) == ROLE_RELATION:
            role_evidence.setdefault(
                ObjectRef(str(row.resource_type), str(row.resource_id)),
                [],
            ).append(item)

    declared = declared_role_refs(schema)
    effective = set(role_evidence)
    implied_by: dict[ObjectRef, ObjectRef] = {}
    hierarchy = list(
        active_relationship_model()
        .objects.filter(
            resource_type__in=schema_role_resource_types(),
            relation=ROLE_INCLUDES_RELATION,
        )
        .order_by_resource()
    )
    while True:
        added = False
        for row in hierarchy:
            child = ObjectRef(str(row.subject_type), str(row.subject_id))
            parent = ObjectRef(str(row.resource_type), str(row.resource_id))
            if str(row.optional_subject_relation) or child not in effective or parent in effective:
                continue
            effective.add(parent)
            implied_by[parent] = child
            added = True
        if not added:
            break
    metadata = {
        ObjectRef.parse(row.id): row
        for row in IAMRoleRow.from_refs(
            effective,
            schema=schema,
            declared_refs=declared,
        )
    }
    evidence_sources = [
        SubjectRef.of(
            str(item.row.subject_type),
            str(item.row.subject_id),
            str(item.row.optional_subject_relation),
        )
        for items in role_evidence.values()
        for item in items
    ]
    labels = {ref: str(instance) for ref, instance in resolve_subjects(evidence_sources).items()}
    result: list[IAMPrincipalRoleRow] = []
    for role in sorted(effective, key=str):
        candidates = sorted(role_evidence.get(role, []), key=lambda item: not item.direct)
        source_ref = None
        if candidates:
            source_row = candidates[0].row
            source_ref = SubjectRef.of(
                str(source_row.subject_type),
                str(source_row.subject_id),
                str(source_row.optional_subject_relation),
            )
        implied_source = implied_by.get(role)
        if source_ref is None and implied_source is not None:
            source_ref = SubjectRef(implied_source)
        public_source = public_subject_ref(source_ref) if source_ref is not None else None
        role_metadata = metadata[role]
        result.append(
            IAMPrincipalRoleRow(
                id=str(role),
                role=str(role),
                role_name=role_metadata.label,
                namespace=role_metadata.namespace,
                source=str(public_source) if public_source is not None else "",
                source_label=(
                    labels.get(source_ref)
                    or (role_label(source_ref.subject_id) if is_role_type(source_ref.subject_type) else None)
                    or str(public_source)
                )
                if source_ref is not None
                else "Inherited",
                direct=bool(candidates and candidates[0].direct),
            )
        )
    return result


def _principal_grants(
    evidence: list[_BindingEvidence], *, viewer: models.Model | None = None,
) -> list[IAMPrincipalGrantRow]:
    """Project non-role binding evidence and batch its readable source labels."""

    selected = [item for item in evidence if not is_role_type(str(item.row.resource_type))]
    targets = _binding_targets(item.row for item in selected)
    source_refs = [
        SubjectRef.of(
            str(item.row.subject_type),
            str(item.row.subject_id),
            str(item.row.optional_subject_relation),
        )
        for item in selected
    ]
    public_sources = {ref: public_subject_ref(ref) for ref in source_refs}
    labels = (
        assignment_subject_labels(map(str, public_sources.values()), actor=viewer)
        if viewer is not None
        else {str(public_sources[ref]): str(instance) for ref, instance in resolve_subjects(source_refs).items()}
    )
    result: list[IAMPrincipalGrantRow] = []
    for item, source_ref in zip(selected, source_refs, strict=True):
        row = item.row
        resource_type = str(row.resource_type)
        resource_id = str(row.resource_id)
        target_model, target_id = targets[(resource_type, resource_id)]
        public_resource = public_subject_ref(SubjectRef.of(resource_type, resource_id))
        public_source = public_sources[source_ref]
        grant_resource_id = public_resource.subject_id if viewer is not None else resource_id
        grant_subject_id = public_source.subject_id if viewer is not None else source_ref.subject_id
        result.append(
            IAMPrincipalGrantRow(
                id=grant_public_id(
                    resource_type=resource_type,
                    resource_id=grant_resource_id,
                    relation=str(row.relation),
                    subject_type=source_ref.subject_type,
                    subject_id=grant_subject_id,
                    optional_subject_relation=source_ref.optional_relation,
                    caveat_name=str(row.caveat_name),
                ),
                resource=str(public_resource),
                resource_type=resource_type,
                resource_id=public_resource.subject_id,
                relation=str(row.relation),
                source=str(public_source),
                source_label=labels.get(str(public_source)) or str(public_source),
                direct=item.direct,
                caveat_name=str(row.caveat_name),
                target_model=target_model,
                target_id=target_id,
            )
        )
    return result


def _principal_permissions(
    grants: list[IAMPrincipalGrantRow],
    roles: list[IAMPrincipalRoleRow],
    *,
    schema: Schema,
) -> list[IAMPrincipalPermissionRow]:
    """Expand explicit grants and effective roles through native schema reach."""

    rows: dict[tuple[str, str, str, str], IAMPrincipalPermissionRow] = {}
    for grant_row in grants:
        for permission_name in permissions_reaching_relation(
            schema,
            grant_row.resource_type,
            grant_row.relation,
        ):
            source = f"{grant_row.resource}#{grant_row.relation}"
            key = (grant_row.resource_type, grant_row.resource_id, permission_name, source)
            rows[key] = IAMPrincipalPermissionRow(
                id="|".join(key),
                resource=grant_row.resource,
                resource_type=grant_row.resource_type,
                resource_id=grant_row.resource_id,
                permission=permission_name,
                source=source,
                direct=grant_row.direct,
                caveat_name=grant_row.caveat_name,
                target_model=grant_row.target_model,
                target_id=grant_row.target_id,
            )

    definitions = sorted(schema.definitions, key=lambda item: item.resource_type)
    for role_row in roles:
        role = ObjectRef.parse(role_row.role)
        for definition in definitions:
            for permission_definition in definition.permissions:
                if role not in permission_object_sources(
                    schema,
                    definition.resource_type,
                    permission_definition.name,
                    object_type=role.resource_type,
                ):
                    continue
                resource = f"{definition.resource_type}:*"
                key = (
                    definition.resource_type,
                    "*",
                    permission_definition.name,
                    role_row.role,
                )
                rows[key] = IAMPrincipalPermissionRow(
                    id="|".join(key),
                    resource=resource,
                    resource_type=definition.resource_type,
                    resource_id="*",
                    permission=permission_definition.name,
                    source=role_row.role,
                    direct=role_row.direct,
                    caveat_name="",
                    target_model=None,
                    target_id=None,
                )
    return [rows[key] for key in sorted(rows)]


def _binding_targets(rows: Iterable[Any]) -> dict[tuple[str, str], tuple[str | None, str | None]]:
    """Resolve model-backed binding targets in one native batch per resource type."""

    targets: dict[tuple[str, str], tuple[str | None, str | None]] = {}
    candidates: dict[tuple[str, str], tuple[type[Any], SubjectRef]] = {}
    for row in rows:
        resource_type = str(row.resource_type)
        resource_id = str(row.resource_id)
        key = (resource_type, resource_id)
        if is_role_type(resource_type):
            targets[key] = ("iam.Role", role_ref(resource_type, resource_id))
            continue
        model = model_for_resource_type(resource_type)
        if model is None or not model._meta.managed:
            targets[key] = (None, None)
            continue
        candidates[key] = (model, SubjectRef.of(resource_type, resource_id))

    resolved = resolve_subjects(ref for _, ref in candidates.values())
    for key, (model, ref) in candidates.items():
        instance = resolved.get(ref)
        targets[key] = (
            model._meta.label,
            public_id_for(model, instance.pk) if instance is not None else None,
        )
    return targets


def schema_role_resource_types() -> set[str]:
    """Return role resource types declared by the installed REBAC schema."""

    return {
        definition.resource_type
        for definition in rebac_backend().schema().definitions
        if is_role_type(definition.resource_type)
    }


def permission_conditions(schema: Schema, resource_type: str, permission_name: str) -> list[str]:
    """Return source condition labels for a REBAC permission."""

    sources = permission_sources(schema, resource_type, permission_name)
    names = {
        *sources.direct_relations,
        *(f"{via}->{target}" for via, target in sources.arrows),
        *sources.builtins,
        *sources.subpermissions,
    }
    return sorted(names) or ["nil"]


def permission_schema() -> tuple[Schema, list[Definition]]:
    """Return the native installed schema and its deterministically ordered definitions."""

    schema = rebac_backend().schema()
    definitions = sorted(schema.definitions, key=lambda item: item.resource_type)
    return schema, definitions[:PERMISSION_HUB_LIST_CAP]


def clamped_peek_limit(value: int) -> int:
    """Return a bounded overview preview size."""

    return max(0, min(value, IAM_OVERVIEW_MAX_PEEK_LIMIT))


def overview_namespaces(
    roles: list[IAMRoleRow],
    grants: QuerySet[Any],
) -> list[OverviewNamespaceInfo]:
    """Return namespace-level role and direct-grant counts."""

    counts: dict[str, dict[str, int]] = {}
    for role in roles:
        entry = counts.setdefault(role.namespace, {"roles": 0, "grants": 0})
        entry["roles"] += 1

    for row in grants:
        namespace = role_namespace(str(row.resource_type))
        entry = counts.setdefault(namespace, {"roles": 0, "grants": 0})
        entry["grants"] += 1

    return [
        OverviewNamespaceInfo(
            namespace=namespace,
            role_count=count["roles"],
            grant_count=count["grants"],
        )
        for namespace, count in sorted(counts.items())
    ]


def privileged_role_refs() -> set[str]:
    """Return role refs that the installed REBAC schema treats as privileged."""

    schema = rebac_backend().schema()
    refs: set[str] = set()
    universal_role = platform_admin_role()
    if universal_role:
        refs.add(str(universal_role))
    role_resource_types = schema_role_resource_types()
    for definition in schema.definitions:
        for permission_name in PRIVILEGED_PERMISSION_NAMES:
            for role_resource_type in role_resource_types:
                refs.update(
                    str(role)
                    for role in permission_object_sources(
                        schema,
                        definition.resource_type,
                        permission_name,
                        object_type=role_resource_type,
                    )
                )
    return refs


def _privileged_grant_rows(grant_rows: RelationshipQuerySet | RelationshipRegistryQuerySet) -> QuerySet[Any]:
    """Return grant rows whose role is privileged by the installed schema.

    Matching goes through the queryset's own ``for_resource`` (both
    relationship storage modes translate it): a raw ``Q(resource_type=…,
    resource_id=…)`` would bypass the registry mode's kwarg translation and
    fail on the FK-backed model.
    """

    rows: QuerySet[Any] | None = None
    for role in sorted(privileged_role_refs()):
        role_object = ObjectRef.parse(role)
        matched = grant_rows.for_resource(
            role_object.resource_type,
            role_object.resource_id,
        )
        rows = matched if rows is None else rows | matched
    if rows is None:
        return cast(QuerySet[Any], grant_rows.none())
    return cast(QuerySet[Any], rows)
