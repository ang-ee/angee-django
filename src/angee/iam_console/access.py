"""Who has access to what: role and grant lists, and one person's or group's access, read from rebac."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from django.apps import apps
from django.db.models import Q
from pydantic import BaseModel
from rebac import ObjectRef, SubjectRef, check_new, evaluator_scope, resolve_subjects, roles
from rebac import backend as rebac_backend
from rebac.models import active_relationship_model
from rebac.resources import model_for_resource_type
from rebac.roles import ROLE_RELATION, ROLE_TYPE_SUFFIX, is_role_type
from rebac.schema import Schema, named_object_refs, relation_is_writable, render_allowed_subject

from angee.base.identity import public_subject_ref
from angee.iam.models import SUBJECT_KINDS

LIST_LIMIT = 1000


class RoleRow(BaseModel):
    id: str
    role_id: str
    namespace: str
    label: str
    declared: bool
    grantable: bool

    @staticmethod
    def types(schema: Schema) -> list[str]:
        return sorted(d.resource_type for d in schema.definitions if is_role_type(d.resource_type))

    @staticmethod
    def namespace_of(resource_type: str) -> str:
        return resource_type.removesuffix(ROLE_TYPE_SUFFIX)

    @staticmethod
    def is_grantable(schema: Schema, role: ObjectRef) -> bool:
        """A role the schema declares and whose membership is written as tuples, not computed."""
        declared = role in named_object_refs(schema, object_type=role.resource_type)
        return declared and relation_is_writable(schema, resource=role, relation=ROLE_RELATION)

    @classmethod
    def catalog(cls) -> list[RoleRow]:
        """Declared roles, plus roles only old grants still name, so an admin can revoke those grants."""
        schema = rebac_backend().schema()
        declared = {ref for kind in cls.types(schema) for ref in named_object_refs(schema, object_type=kind)}
        granted_ids = GrantRow.relationships(schema).values_list("resource_type", "resource_id").distinct()
        granted = {ObjectRef(resource_type, resource_id) for resource_type, resource_id in granted_ids}
        rows = [
            cls._of(ref, declared=ref in declared, can_grant=cls.is_grantable(schema, ref))
            for ref in declared | granted
        ]
        return sorted(rows, key=lambda row: (row.namespace, row.role_id))

    @classmethod
    def _of(cls, ref: ObjectRef, *, declared: bool, can_grant: bool) -> RoleRow:
        role_id = str(ref.resource_id)
        return cls(
            id=str(ref),
            role_id=role_id,
            namespace=cls.namespace_of(ref.resource_type),
            label=role_id.replace("_", " ").replace("-", " ").title(),
            declared=declared,
            grantable=can_grant,
        )


class GrantRow(BaseModel):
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
    def relationships(cls, schema: Schema) -> Any:
        """Direct role grants to a user or to a group's members."""
        kinds = Q()
        for subject_type, relation in SUBJECT_KINDS:
            kinds |= Q(subject_type=subject_type, optional_subject_relation=relation)
        rows = active_relationship_model().objects.filter(
            resource_type__in=RoleRow.types(schema), relation=ROLE_RELATION
        )
        return rows.filter(kinds).order_by_resource()

    @classmethod
    def catalog(cls) -> list[GrantRow]:
        rows = list(cls.relationships(rebac_backend().schema())[:LIST_LIMIT])
        subjects = [SubjectRef.of(row.subject_type, row.subject_id, row.optional_subject_relation) for row in rows]
        labels = {subject: str(found) for subject, found in resolve_subjects(subjects).items()}
        return [cls._of(row, subject, labels.get(subject)) for row, subject in zip(rows, subjects, strict=True)]

    @classmethod
    def _of(cls, row: Any, subject: SubjectRef, label: str | None) -> GrantRow:
        public = public_subject_ref(subject)
        role = str(ObjectRef(row.resource_type, row.resource_id))
        caveat = str(row.caveat_name)
        return cls(
            id=f"{public}|{role}|{caveat}",
            subject=str(public),
            subject_id=public.subject_id,
            subject_type=subject.subject_type,
            subject_relation=subject.optional_relation,
            subject_label=label or str(public),
            role=role,
            role_name=str(row.resource_id),
            namespace=RoleRow.namespace_of(row.resource_type),
            caveat_name=caveat,
        )


@dataclass(frozen=True)
class PrincipalRole:
    id: str
    role: str
    role_name: str
    namespace: str
    source: str
    source_label: str
    direct: bool


@dataclass(frozen=True)
class PrincipalPermission:
    id: str
    resource_type: str
    permission: str


@dataclass(frozen=True)
class PrincipalAccess:
    """What one person or group holds: roles, and what they may do on each kind of record."""

    subject: str
    roles: list[PrincipalRole]
    permissions: list[PrincipalPermission]

    @classmethod
    def of(cls, subject: SubjectRef) -> PrincipalAccess:
        schema = rebac_backend().schema()
        with evaluator_scope():
            return cls(
                subject=str(public_subject_ref(subject)),
                roles=cls._roles(subject),
                permissions=cls._permissions(subject, schema),
            )

    @staticmethod
    def _roles(subject: SubjectRef) -> list[PrincipalRole]:
        """Direct roles, then roles held through each of the person's groups."""
        sources: list[tuple[SubjectRef, str, bool]] = [(subject, "", True)]
        if subject.subject_type == "auth/user":
            groups = apps.get_model("iam", "Group").objects.filter(members__pk=subject.subject_id)
            sources += [(SubjectRef.of("auth/group", str(group.pk), "member"), str(group), False) for group in groups]
        rows = []
        for source, label, direct in sources:
            public = str(public_subject_ref(source))
            rows.extend(
                PrincipalRole(
                    id=f"{public}|{role}",
                    role=str(role),
                    role_name=str(role.resource_id),
                    namespace=RoleRow.namespace_of(role.resource_type),
                    source=public,
                    source_label=label,
                    direct=direct,
                )
                for role in roles.roles_of(source)
            )
        return sorted(rows, key=lambda row: (not row.direct, row.role))

    @staticmethod
    def _permissions(subject: SubjectRef, schema: Schema) -> list[PrincipalPermission]:
        """Type-level answers, as on a new record: role-backed permissions hold, row-backed ones do not."""
        rows = []
        for definition in sorted(schema.definitions, key=lambda d: d.resource_type):
            if model_for_resource_type(definition.resource_type) is None:
                continue
            for permission in definition.permissions:
                # rebac names per-field write rules `write__<field>`; they are not actions on a record.
                if "__" in permission.name:
                    continue
                if check_new(subject=subject, action=permission.name, resource_type=definition.resource_type).allowed:
                    ref = f"{definition.resource_type}#{permission.name}"
                    rows.append(PrincipalPermission(ref, definition.resource_type, permission.name))
        return rows


class RelationshipRow(BaseModel):
    id: str
    resource_type: str
    resource_id: str
    relation: str
    subject_type: str
    subject_id: str
    subject_relation: str
    caveat_name: str

    @classmethod
    def catalog(cls) -> list[RelationshipRow]:
        """rebac's stored tuples as they are, for debugging."""
        rows = active_relationship_model().objects.order_by_resource()[:LIST_LIMIT]
        return [
            cls(
                id=str(row.pk),
                resource_type=str(row.resource_type),
                resource_id=str(row.resource_id),
                relation=str(row.relation),
                subject_type=str(row.subject_type),
                subject_id=str(row.subject_id),
                subject_relation=str(row.optional_subject_relation),
                caveat_name=str(row.caveat_name),
            )
            for row in rows
        ]


@dataclass(frozen=True)
class SchemaRelation:
    name: str
    allowed_subject_types: list[str]


@dataclass(frozen=True)
class SchemaPermission:
    name: str
    expression: str


@dataclass(frozen=True)
class SchemaDefinition:
    resource_type: str
    relations: list[SchemaRelation]
    permissions: list[SchemaPermission]

    @classmethod
    def all(cls) -> list[SchemaDefinition]:
        """The installed zed schema: each type with its relations and permission rules."""
        return [
            cls(
                resource_type=definition.resource_type,
                relations=[
                    SchemaRelation(relation.name, [render_allowed_subject(s) for s in relation.allowed_subjects])
                    for relation in sorted(definition.relations, key=lambda r: r.name)
                ],
                permissions=[
                    SchemaPermission(permission.name, permission.raw_text)
                    for permission in sorted(definition.permissions, key=lambda p: p.name)
                ],
            )
            for definition in sorted(rebac_backend().schema().definitions, key=lambda d: d.resource_type)
        ]


@dataclass(frozen=True)
class NamespaceCount:
    namespace: str
    role_count: int
    grant_count: int


@dataclass(frozen=True)
class Overview:
    user_count: int
    role_count: int
    grant_count: int
    relationship_count: int
    namespaces: list[NamespaceCount]

    @classmethod
    def build(cls) -> Overview:
        roles_by_space = Counter(row.namespace for row in RoleRow.catalog())
        grants = GrantRow.relationships(rebac_backend().schema())
        grants_by_space = Counter(
            RoleRow.namespace_of(resource_type) for resource_type in grants.values_list("resource_type", flat=True)
        )
        spaces = sorted(roles_by_space.keys() | grants_by_space.keys())
        return cls(
            user_count=apps.get_model("iam", "User").objects.count(),
            role_count=roles_by_space.total(),
            grant_count=grants_by_space.total(),
            relationship_count=active_relationship_model().objects.count(),
            namespaces=[NamespaceCount(space, roles_by_space[space], grants_by_space[space]) for space in spaces],
        )
