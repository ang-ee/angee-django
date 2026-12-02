"""Retain prior conversation visibility and retire caller-bound execution.

Copy to the host's next native agents migration and use the host's explicit
agents leaf whose state contains protected_deployment. Quiesce web and worker
before applying it. The host must retain the old REBAC schema until after this
migration, then sync the new permissions before restarting the application.
"""

from __future__ import annotations

from functools import cache
from typing import Any

from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps
from django.utils import timezone
from django_compose.operations import IntendedRemoveField
from rebac import ObjectRef, SubjectRef, app_settings, backend, user_subject_type
from rebac.models import active_relationship_model

from angee.base.models.audit import retained_set_null

_SESSION = "agents/session"
_OPEN_TURNS = ("pending", "running", "awaiting_approval")


def migrate_principals(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Close caller-mode histories and retain only each old session's admitted readers."""

    alias = schema_editor.connection.alias
    if schema_editor.connection.vendor == "postgresql":
        # State updates and column retirement share one migration transaction.
        schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    active_storage = active_relationship_model()
    if active_storage.objects.db != alias:
        raise RuntimeError("The agents and active REBAC relationship tables must use the same database.")
    relationship = apps.get_model("rebac", active_storage.__name__)
    grants = relationship._base_manager.using(alias)
    registry = apps.get_model("rebac", "RebacResource")._base_manager.using(alias)
    content_types = apps.get_model("contenttypes", "ContentType")._base_manager.using(alias)
    sessions = apps.get_model("agents", "AgentSession")._base_manager.using(alias).order_by("pk")
    turns = apps.get_model("agents", "AgentTurn")._base_manager.using(alias).order_by()
    agents = apps.get_model("agents", "Agent")._base_manager.using(alias).order_by()
    user_type = user_subject_type()
    admin_role = (
        ObjectRef.parse(configured_admin) if (configured_admin := app_settings.REBAC_UNIVERSAL_ADMIN_ROLE) else None
    )

    @cache
    def could_call(user_id: Any, agent_id: Any) -> bool:
        return backend().check_access(
            subject=SubjectRef(ObjectRef(user_type, str(user_id))),
            action="call",
            resource=ObjectRef("agents/agent", str(agent_id)),
        ).allowed

    @cache
    def registry_id(kind: str, identifier: str, app_label: str = "", model: str = "") -> Any:
        defaults: dict[str, Any] = {}
        if model:
            content_type, _ = content_types.get_or_create(app_label=app_label, model=model)
            defaults = {"content_type_id": content_type.pk, "object_pk": identifier}
        row, _ = registry.get_or_create(resource_type=kind, resource_id=identifier, defaults=defaults)
        return row.pk

    def grant(session_id: Any, relation: str, subject: ObjectRef, userset: str = "") -> None:
        common = {
            "relation": relation,
            "optional_subject_relation": userset,
            "caveat_name": "",
        }
        if relationship.__name__ == "RelationshipRegistry":
            app, model = settings.AUTH_USER_MODEL.lower().split(".") if subject.resource_type == user_type else ("", "")
            grants.get_or_create(
                resource_fk_id=registry_id(_SESSION, str(session_id), "agents", "agentsession"),
                subject_fk_id=registry_id(subject.resource_type, subject.resource_id, app, model),
                **common,
            )
        else:
            grants.get_or_create(
                resource_type=_SESSION,
                resource_id=str(session_id),
                subject_type=subject.resource_type,
                subject_id=subject.resource_id,
                **common,
            )

    for session in sessions.select_related("user", "agent").iterator(chunk_size=500):
        if session.protected_deployment is not None:
            # The old policy granted only the active human creator, while they could call the agent.
            if session.user_id and session.user.is_active and session.user.kind == "person" and could_call(
                session.user_id, session.agent_id,
            ):
                user = ObjectRef(user_type, str(session.user_id))
                grant(session.pk, "reader", user)
                grant(session.pk, "inspector", user)
            continue
        # Existing service-principal sessions already admitted the creator, service and platform operators.
        if session.user_id is not None:
            user = ObjectRef(user_type, str(session.user_id))
            grant(session.pk, "inspector", user)
            if could_call(session.user_id, session.agent_id):
                grant(session.pk, "contributor", user)
        if session.agent.user_id is not None:
            grant(session.pk, "inspector", ObjectRef(user_type, str(session.agent.user_id)))
        if admin_role is not None:
            grant(session.pk, "inspector", admin_role, "member")

    retired = sessions.filter(protected_deployment__isnull=False).order_by()
    now = timezone.now()
    turns.filter(session_id__in=retired.values("pk"), status__in=_OPEN_TURNS).update(
        status="canceled", updated_at=now,
    )
    retired.exclude(status="closed").update(status="closed", updated_at=now)
    agents.filter(runtime_class="pydantic_user").update(runtime_class="pydantic_restricted")


class Migration(migrations.Migration):
    dependencies = [
        ("agents", "0000_agents_leaf"),
        ("rebac", "0010_caveat_key_database_default"),
    ]
    operations = [
        migrations.RunPython(migrate_principals),
        IntendedRemoveField("agentsession", "protected_deployment"),
        migrations.AlterField(
            "agentsession", "user",
            models.ForeignKey(
                settings.AUTH_USER_MODEL, blank=True, editable=False, null=True,
                on_delete=retained_set_null, related_name="+",
            ),
        ),
    ]
