"""Contracts for the reusable Django test composition."""

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import ObjectRef, actor_context, backend, system_context, to_subject_ref
from rebac.conf import app_settings
from rebac.models import Relationship, RelationshipRegistry, SchemaDefinition
from rebac.roles import grant

from angee.agents.testing import models as agents_models
from angee.base.testing import fixtures as testing_fixtures
from angee.base.testing.fixtures import SESSION_BASELINE, database_rows, relationship_storage
from angee.base.testing.host import SETTINGS_MODULE, host_environ, postgres_database, write
from angee.base.testing.host import test_apps as declared_test_apps
from angee.decisions.testing import models as decisions_models
from angee.integrate.testing import integration as integration_models
from angee.integrate.testing import models as integrate_models
from angee.messaging.testing import models as messaging_models
from angee.portfolio.testing import models as portfolio_models
from angee.projects.testing import models as projects_models
from angee.sequence.testing import models as sequence_models
from angee.spaces.testing import models as spaces_models
from angee.tags.testing import models as tags_models
from angee.workflows import models as workflow_sources
from angee.workflows.states import RunOrigin
from angee.workflows.testing import models as workflow_models
from angee.workflows.testing.models import Workflow, WorkflowRun, WorkflowVersion


def test_shared_fixture_plugin_imports_before_django_setup(tmp_path: Path) -> None:
    """Native pytest workers import explicit plugins and the GraphQL guard before populating Django apps."""

    environment = dict(os.environ)
    environment.pop("DJANGO_SETTINGS_MODULE", None)
    environment["PYTHONPATH"] = os.pathsep.join(sys.path)
    result = subprocess.run(
        [sys.executable, "-c", """
import sys
from django.apps import apps
from django.conf import settings
import angee.base.testing.fixtures
import angee.base.testing.queries
import angee.graphql.testing.documents
assert not any(name == "angee.provenance" or name.startswith("angee.provenance.") for name in sys.modules)
assert not apps.ready
assert not settings.configured
"""],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("shared_models", (
    agents_models, decisions_models, integrate_models, integration_models,
    messaging_models, portfolio_models, projects_models,
    sequence_models, spaces_models, tags_models, workflow_models,
))
def test_native_database_setup_creates_shared_model_tables(db: None, shared_models) -> None:
    """Shared tables exist without requesting the permission-sync fixture."""

    tables = {
        model._meta.db_table
        for model in apps.get_models()
        if model.__module__ == shared_models.__name__ and model._meta.managed
    }

    assert tables
    assert tables <= set(connection.introspection.table_names())


@pytest.mark.parametrize("case", ("first", "second"))
def test_native_database_cleanup_isolates_shared_models(db: None, case: str) -> None:
    """Each native rollback-isolated test starts with no prior shared-model row."""

    with system_context(reason="test native database isolation"):
        assert not Workflow.objects.filter(key="native-table-isolation").exists()
        workflow = Workflow.objects.create(key="native-table-isolation", name=f"Native isolation {case}")
        assert Workflow.objects.get(pk=workflow.pk).name == f"Native isolation {case}"


@pytest.mark.parametrize("model", (Workflow, WorkflowRun))
def test_shared_models_preserve_source_grant_contract(model) -> None:
    """Reusable compositions preserve all source model share declarations."""

    source = getattr(workflow_sources, model.__name__)
    assert model.get_rebac_grantable() == source.get_rebac_grantable()


def test_decision_resources_register_once_from_central_models() -> None:
    """Decision tests use one concrete registration independent of workflow test models."""
    assert {model.__name__ for model in apps.get_models() if model._meta.app_label == "decisions"} == {
        "Decision", "DecisionRecord",
    }
    assert all(
        apps.get_model("decisions", name).__module__ == decisions_models.__name__
        for name in ("Decision", "DecisionRecord")
    )


def test_workflow_run_reads_through_the_version_workflow_relation(db: None) -> None:
    """Forward FK paths inherit workflow access without copying its foreign key."""

    with system_context(reason="workflow forward relation fixture"):
        owner = get_user_model().objects.create_user(username="workflow-owner")
        runner = get_user_model().objects.create_user(username="workflow-runner")
        workflow = Workflow.objects.create(key="forward-relation", name="Forward relation", created_by=owner)
        version = WorkflowVersion.objects.create(workflow=workflow, number=1, document={}, content_hash="0" * 64)
        run = WorkflowRun.objects.create(version=version, run_as=runner, origin=RunOrigin.MANUAL)
    with actor_context(owner):
        assert WorkflowRun.objects.filter(pk=run.pk).exists()


@pytest.mark.entrypoint_boundaries
@pytest.mark.django_db(transaction=True)
def test_a_flush_restores_the_recorded_session_baseline(pytestconfig: pytest.Config) -> None:
    """A flush drops committed rows and restores every baseline row, keys included, under a warm content-type cache."""

    ContentType.objects.create(app_label="baseline", model="committed")

    call_command("flush", interactive=False, reset_sequences=False, verbosity=0)

    restored, baseline = (
        {table: sorted(values, key=repr) for table, _, values in rows}
        for rows in (database_rows(connection), pytestconfig.stash[SESSION_BASELINE])
    )
    assert restored == baseline
    with system_context(reason="tests.testing.baseline"):
        models = (SchemaDefinition, apps.get_model("provenance", "Rule"), apps.get_model("resources", "Resource"))
        assert all(model._base_manager.exists() for model in models)
    with CaptureQueriesContext(connection) as queries:
        ContentType.objects.get_for_model(Workflow)
    assert not queries


def _storages() -> tuple[str, str]:
    """The host's configured relationship storage, then the other one."""

    configured = app_settings.REBAC_LOCAL_BACKEND_STORAGE
    return configured, "denormalized" if configured == "registry" else "registry"


def _rows(storage: str) -> int:
    return (RelationshipRegistry if storage == "registry" else Relationship)._base_manager.count()


def _holds(subject: object, action: str, resource: ObjectRef) -> bool:
    return backend().check_access(subject=to_subject_ref(subject), action=action, resource=resource).allowed


def test_relationship_storage_carries_the_baseline_into_either_storage_and_back(db: None) -> None:
    """A baseline grant reads in the other storage, and a grant written there reads back in the configured one."""

    del db
    configured, other = _storages()
    baseline_user = get_user_model().objects.create_user(username="storage-admin")
    baseline_role = ObjectRef("angee/role", "admin")
    with system_context(reason="fixtures.load"):
        grant(actor=baseline_user, role=str(baseline_role))
    auditor = get_user_model().objects.create_user(username="storage-auditor")
    auditors = ObjectRef("angee/role", "auditor")
    before = _rows(other)
    with relationship_storage(other):
        assert app_settings.REBAC_LOCAL_BACKEND_STORAGE == other
        assert _holds(baseline_user, "member", baseline_role)
        with system_context(reason="tests.testing.relationship_storage"):
            grant(actor=auditor, role=str(auditors))
        with relationship_storage(configured):
            assert app_settings.REBAC_LOCAL_BACKEND_STORAGE == configured
            assert _holds(auditor, "member", auditors) and _holds(baseline_user, "member", baseline_role)
        # Back in the other storage: its own rows stand; the configured table lost what the inner block added.
        assert _holds(auditor, "member", auditors)
    assert app_settings.REBAC_LOCAL_BACKEND_STORAGE == configured
    assert _rows(other) == before
    assert not _holds(auditor, "member", auditors) and _holds(baseline_user, "member", baseline_role)


def test_relationship_storage_restores_the_setting_and_the_table_when_the_block_raises(db: None) -> None:
    del db
    configured, other = _storages()
    user = get_user_model().objects.create_user(username="storage-rollback")
    with system_context(reason="fixtures.load"):
        grant(actor=user, role="angee/role:admin")
    before = _rows(other)
    with pytest.raises(RuntimeError, match="inside the block"), relationship_storage(other):
        assert _rows(other) > before
        raise RuntimeError("inside the block")
    assert app_settings.REBAC_LOCAL_BACKEND_STORAGE == configured
    assert _rows(other) == before


def test_relationship_storage_of_the_active_storage_copies_nothing(db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    del db
    configured, other = _storages()
    copies: list[tuple[object, ...]] = []
    monkeypatch.setattr(testing_fixtures, "call_command", lambda *args, **kwargs: copies.append(args))
    before = _rows(other)
    with relationship_storage(configured):
        assert app_settings.REBAC_LOCAL_BACKEND_STORAGE == configured
    assert copies == [] and _rows(other) == before


def test_composed_test_host_uses_its_own_service_settings(tmp_path: Path) -> None:
    environment = {
        "CACHE_URL": "deployment-cache",
        "REDIS_URL": "deployment-redis",
        "CELERY_BROKER_URL": "deployment-broker",
        "HYPOTHESIS_STORAGE_DIRECTORY": "/deployment/hypothesis",
        "DATABASE_URL": "deployment-database",
        "SENTRY_DSN": "deployment-monitoring",
        "ANGEE_PROJECT_DIR": "/deployment",
        "YAMLCONF_CONFFILE": "/deployment/settings.yaml",
        "DJANGO_SETTINGS_MODULE": "deployment",
        "PYTHONPATH": "/test-imports",
        "PATH": "/tools",
    }
    assert host_environ(tmp_path, environment) == {
        "CELERY_BROKER_URL": "memory://",
        "HYPOTHESIS_STORAGE_DIRECTORY": str(tmp_path / ".hypothesis"),
        "PYTHONPATH": os.pathsep.join((str(tmp_path), "/test-imports")),
        "PATH": "/tools",
        "PYTHONSAFEPATH": "1",
        "DJANGO_SETTINGS_MODULE": SETTINGS_MODULE,
    }


def test_addon_host_reads_companion_apps_from_native_config(tmp_path: Path) -> None:
    config = tmp_path / "pytest.ini"
    config.write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    assert declared_test_apps(config) == ()
    config.write_text("[pytest]\nangee_test_apps = angee.iam\n    angee.scheduling\n", encoding="utf-8")
    assert declared_test_apps(config) == ("angee.iam", "angee.scheduling")


def test_postgres_test_names_distinguish_host_and_source_database(tmp_path: Path) -> None:
    first = "postgresql://postgres@127.0.0.1/source_a"
    second = "postgresql://postgres@127.0.0.1/source_b"
    host = tmp_path / "host"
    name = postgres_database(first, host)["TEST"]["NAME"]
    assert name == postgres_database(first, host)["TEST"]["NAME"]
    assert name != postgres_database(second, host)["TEST"]["NAME"]
    assert name != postgres_database(first, tmp_path / "other-host")["TEST"]["NAME"]
    assert len(name + "_gw12345") <= 63


def test_test_host_replaces_world_readable_settings_with_private_file(tmp_path: Path) -> None:
    settings_file = tmp_path / "settings.yaml"
    settings_file.touch(mode=0o644)
    write(tmp_path, (), {"ENGINE": "django.db.backends.postgresql", "PASSWORD": "synthetic"})
    assert stat.S_IMODE(settings_file.stat().st_mode) == 0o600
