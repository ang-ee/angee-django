"""The console's GraphQL: roles, grants, access, overview, schema and stored tuples. Admins only."""

from __future__ import annotations

from typing import Any

import strawberry
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from rebac import ObjectRef, SubjectRef, resolve_subjects, roles, system_context
from rebac import backend as rebac_backend
from rebac.roles import is_role_type

from angee.graphql.data.pydantic_resource import hasura_pydantic_resource
from angee.iam.permissions import ADMIN_PERMISSION_CLASSES, PlatformAdminPermission
from angee.iam_console.access import (
    GrantRow,
    NamespaceCount,
    Overview,
    PrincipalAccess,
    PrincipalPermission,
    PrincipalRole,
    RelationshipRow,
    RoleRow,
    SchemaDefinition,
    SchemaPermission,
    SchemaRelation,
)


def _admins_only(rows: Any) -> Any:
    def read(info: strawberry.Info) -> list[Any]:
        # A list answers a non-admin with no rows instead of an error, so the page shows "nothing here".
        if not PlatformAdminPermission().has_permission(None, info):
            return []
        with system_context(reason="iam_console.lists"):
            return rows()

    return read


_ROLE_RESOURCE = hasura_pydantic_resource(
    RoleRow,
    name="iam_roles",
    model_label="iam.Role",
    filterable=["id", "role_id", "namespace", "label", "declared", "grantable"],
    sortable=["role_id", "namespace", "label", "declared", "grantable"],
    rows=_admins_only(RoleRow.catalog),
)

_GRANT_RESOURCE = hasura_pydantic_resource(
    GrantRow,
    name="iam_grants",
    model_label="iam.Grant",
    filterable=[
        "id",
        "subject",
        "subject_id",
        "subject_type",
        "subject_relation",
        "subject_label",
        "role",
        "role_name",
        "namespace",
        "caveat_name",
    ],
    record_search_fields=("subject_label", "role_name"),
    sortable=["subject_label", "subject_type", "role", "role_name", "namespace", "caveat_name"],
    rows=_admins_only(GrantRow.catalog),
)


def _subject(value: str) -> SubjectRef:
    subject = get_user_model().objects.parse_subject(value)
    if subject is None:
        raise ValidationError({"subject": "Choose a person (auth/user:<id>) or a group (auth/group:<id>#member)."})
    return subject


def _role(value: str) -> ObjectRef:
    try:
        role = ObjectRef.parse(value)
    except ValueError:
        role = None
    if role is None or not is_role_type(role.resource_type):
        raise ValidationError({"role": "Choose a role (<namespace>/role:<id>)."})
    return role


_RELATIONSHIP_RESOURCE = hasura_pydantic_resource(
    RelationshipRow,
    name="rebac_relationships",
    model_label="iam.Relationship",
    filterable=["id", "resource_type", "relation", "subject_type", "subject_relation", "caveat_name"],
    sortable=["resource_type", "relation", "subject_type"],
    rows=_admins_only(RelationshipRow.catalog),
)

IAMRelationType = strawberry.type(SchemaRelation, name="IAMRelationType")
IAMPermissionType = strawberry.type(SchemaPermission, name="IAMPermissionType")
IAMResourceSchemaType = strawberry.type(SchemaDefinition, name="IAMResourceSchemaType")
IAMOverviewNamespaceType = strawberry.type(NamespaceCount, name="IAMOverviewNamespaceType")
IAMOverviewType = strawberry.type(Overview, name="IAMOverviewType")
IAMPrincipalRoleType = strawberry.type(PrincipalRole, name="IAMPrincipalRoleType")
IAMPrincipalPermissionType = strawberry.type(PrincipalPermission, name="IAMPrincipalPermissionType")
IAMPrincipalAccessType = strawberry.type(PrincipalAccess, name="IAMPrincipalAccessType")


@strawberry.type
class IAMAccessQuery:
    @strawberry.field(permission_classes=ADMIN_PERMISSION_CLASSES)
    def iam_principal_access(self, subject: str) -> IAMPrincipalAccessType:  # type: ignore[valid-type]
        holder = _subject(subject)
        with system_context(reason="iam_console.principal_access"):
            if holder not in resolve_subjects([holder]):
                raise ValidationError({"subject": "This person or group does not exist."})
            return PrincipalAccess.of(holder)

    @strawberry.field(permission_classes=ADMIN_PERMISSION_CLASSES)
    def rebac_schema(self) -> list[IAMResourceSchemaType]:  # type: ignore[valid-type]
        return SchemaDefinition.all()

    @strawberry.field(permission_classes=ADMIN_PERMISSION_CLASSES)
    def iam_overview(self) -> IAMOverviewType:  # type: ignore[valid-type]
        with system_context(reason="iam_console.overview"):
            return Overview.build()


@strawberry.type
class IAMRoleGrantMutation:
    @strawberry.mutation(permission_classes=ADMIN_PERMISSION_CLASSES)
    def grant_role(self, subject: str, role: str) -> bool:
        holder, target = _subject(subject), _role(role)
        with system_context(reason="iam_console.grant_role"):
            if not RoleRow.is_grantable(rebac_backend().schema(), target):
                raise ValidationError({"role": "This role cannot be granted directly."})
            found = resolve_subjects([holder]).get(holder)
            if found is None:
                raise ValidationError({"subject": "This person or group does not exist."})
            if holder.subject_type == "auth/user" and not found.may_hold(target):
                raise ValidationError({"subject": "A guest cannot be an admin. Make them a member first."})
            roles.grant(actor=holder, role=target)
        return True

    @strawberry.mutation(permission_classes=ADMIN_PERMISSION_CLASSES)
    def revoke_role(self, subject: str, role: str) -> bool:
        """Works for a deleted person or an undeclared role too, so old grants can be cleaned up."""
        holder, target = _subject(subject), _role(role)
        with system_context(reason="iam_console.revoke_role"):
            return bool(roles.revoke(actor=holder, role=target))


schemas = {
    "console": {
        "query": [_ROLE_RESOURCE.query, _GRANT_RESOURCE.query, _RELATIONSHIP_RESOURCE.query, IAMAccessQuery],
        "mutation": [IAMRoleGrantMutation],
        "types": [
            *_ROLE_RESOURCE.types,
            *_GRANT_RESOURCE.types,
            *_RELATIONSHIP_RESOURCE.types,
            IAMRelationType,
            IAMPermissionType,
            IAMResourceSchemaType,
            IAMOverviewNamespaceType,
            IAMOverviewType,
            IAMPrincipalRoleType,
            IAMPrincipalPermissionType,
            IAMPrincipalAccessType,
        ],
    },
}
