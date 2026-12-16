"""Angee provision hooks compose native commands in one selected process."""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
import strawberry
import yaml
from django.apps import apps
from django.core import checks
from django.core.management import call_command
from django.core.management.base import CommandError, SystemCheckError
from django.test import override_settings
from django.test.utils import override_system_checks
from django_compose import provision
from django_compose.management.commands.provision import Command
from rebac import schema_changes
from rebac.backends import reset_backend
from rebac.checks import check_schema_sources
from rebac.models import SchemaPermission, SchemaRelation
from rebac.schema import PermRef
from rebac.schema.parser import parse_zed

from angee.base.build import render_zed
from angee.base.rebac_schema import bind_rebac_schema, declared_schema_path
from angee.base.testing import host
from angee.base.testing.packages import write_addon_distribution
from angee.graphql.checks import check_graphql_schemas
from angee.graphql.schema import GraphQLSchemas, SchemaParts
from angee.graphql.sdl import SchemaIntegration
from tests.composed_host import run_composed_tests


@pytest.mark.parametrize("tier", ("master", "install", "demo"))
def test_provision_bootstraps_admin_before_resources(tmp_path: Path, tier: str) -> None:
    """A fresh host can load rows as its configured admin and safely provision again."""

    addon = tmp_path / "addons" / "provision_probe"
    addon.mkdir(parents=True)
    (addon / "__init__.py").write_text("")
    (addon / "models.py").write_text('''\
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import models
from django_compose.models import Composable
from angee.iam.autoconfig import bootstrap_admin_settings
from angee.iam.permissions import is_platform_admin
from angee.resources.loader import AngeeResource
from angee.resources.mixins import ResourceLoadMixin

class ConfigurationResource(AngeeResource):
    def before_save_instance(self, instance, row, **kwargs):
        actor = get_user_model()._default_manager.get_by_natural_key(bootstrap_admin_settings()["username"])
        assert is_platform_admin(actor)
        instance.configured_by = actor
        super().before_save_instance(instance, row, **kwargs)

class Configuration(ResourceLoadMixin, Composable, concrete=True):
    resource_class = ConfigurationResource
    name = models.CharField(max_length=40)
    configured_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)

    class Meta:
        abstract = True
''')
    resource = addon / "resources" / tier / "010_provision_probe.configuration.yaml"
    resource.parent.mkdir(parents=True)
    resource.write_text(yaml.safe_dump({
        "model": "provision_probe.Configuration",
        "rows": [{"xref": "configuration", "fields": {"name": "Configured policy"}}],
    }))
    write_addon_distribution(
        addon, "provision_probe", depends_on=("angee.iam",),
        capabilities={"resources": {tier: [{"path": f"{tier}/{resource.name}"}]}},
    )
    host.write(tmp_path, ("provision_probe",), {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"})
    settings_path = tmp_path / "settings.yaml"
    settings_path.write_text(settings_path.read_text() + yaml.safe_dump({
        "DEBUG": True,
        "ANGEE_RESOURCE_INCLUDE_DEMO": tier == "demo",
        "ANGEE_BOOTSTRAP_ADMIN_USERNAME": "provision-admin",
        "ANGEE_BOOTSTRAP_ADMIN_EMAIL": "provision-admin@example.test",
        "ANGEE_BOOTSTRAP_ADMIN_PASSWORD": "initial-secret",
    }))
    environment = host.host_environ(tmp_path, {
        **os.environ, "PYTHONPATH": os.pathsep.join((str(addon.parent), *sys.path)),
    })
    host.compose(tmp_path, environment, if_stale=False, timeout=120)
    result = subprocess.run([sys.executable, "-c", '''\
import django
django.setup()
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django_compose.serving import verified_receipt
from rebac import system_context

receipt = verified_receipt()
call_command("makemigrations", *receipt.MODEL_LABELS, interactive=False, verbosity=0)
assert not connection.introspection.table_names()
call_command("provision", wait_db=0, verbosity=0)
with system_context(reason="tests.provision.verify"):
    User = get_user_model()
    admin = User.objects.get_by_natural_key("provision-admin")
    assert admin.is_active and admin.is_staff and admin.is_superuser
    assert admin.check_password("initial-secret")
    password = admin.password
    Configuration = apps.get_model("provision_probe", "Configuration")
    configuration = Configuration.objects.get(name="Configured policy")
    assert configuration.configured_by_id == admin.pk
    Resource = apps.get_model("resources", "Resource")
    ledger = Resource.objects.get(source_addon="provision_probe", xref="configuration")
    assert ledger.target_id == str(configuration.pk)

settings.ANGEE_BOOTSTRAP_ADMIN_PASSWORD = "replacement-secret"
call_command("provision", wait_db=0, verbosity=0)
call_command("provision", check=True, wait_db=0, verbosity=0)
with system_context(reason="tests.provision.verify"):
    assert User.objects.filter(username="provision-admin").count() == 1
    admin.refresh_from_db()
    assert admin.password == password
    assert Configuration.objects.get().pk == configuration.pk
    assert Resource.objects.get(source_addon="provision_probe", xref="configuration").pk == ledger.pk
'''], cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=120, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("root_app", ("angee.resources", "angee.iam"))
def test_provision_without_bootstrap_inputs(tmp_path: Path, root_app: str) -> None:
    """Resource-only and IAM hosts provision without implicitly creating an admin."""

    host.write(tmp_path, (root_app,), {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"})
    environment = host.host_environ(tmp_path, {
        name: value for name, value in os.environ.items() if not name.startswith("DJANGO_SUPERUSER_")
    })
    host.compose(tmp_path, environment, if_stale=False, timeout=120)
    result = subprocess.run([sys.executable, "-c", '''\
import django
django.setup()
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django_compose.serving import verified_receipt
from rebac import system_context

call_command("makemigrations", *verified_receipt().MODEL_LABELS, interactive=False, verbosity=0)
assert not connection.introspection.table_names()
call_command("provision", wait_db=0, verbosity=0)
call_command("provision", check=True, wait_db=0, verbosity=0)
with system_context(reason="tests.provision.verify"):
    assert not get_user_model().objects.exists()
'''], cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=120, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def test_native_composed_test_runner_does_not_require_provenance(tmp_path: Path, subtests: pytest.Subtests) -> None:
    """The source test host can run a plain Django app test without addon boundaries."""

    addon = tmp_path / "addons" / "native_probe"
    addon.mkdir(parents=True)
    (addon / "__init__.py").write_text("")
    (addon / "tests.py").write_text(
        'from django.apps import apps\nfrom django.test import SimpleTestCase\n'
        'class CoreTests(SimpleTestCase):\n'
        '    def test_native_host(self):\n'
        '        self.assertTrue(apps.is_installed("django_compose"))\n'
        '        self.assertFalse(apps.is_installed("angee.provenance"))\n'
    )
    run_composed_tests(
        tmp_path, subtests, app=("django.contrib.contenttypes", "django.contrib.auth", "native_probe"),
        sqlite=("native_probe.tests",), addon_dirs=(addon.parent,),
    )


@pytest.mark.django_db
def test_rebac_sync_invalidates_the_native_backend_cache() -> None:
    """The native sync command discards the process-cached REBAC backend."""

    from rebac.backends import backend

    before = backend()
    call_command("rebac", "sync", "--yes", verbosity=0)
    assert backend() is not before


@pytest.mark.django_db
@schema_changes()
def test_provision_sync_replaces_invalid_historical_subject_sets_before_checks() -> None:
    """Old permission usersets cannot prevent sync from installing their replacement."""

    call_command("rebac", "sync", "--yes", verbosity=0)
    relation = SchemaRelation.objects.get(definition__resource_type="angee/role", name="member")
    relation.allowed_subjects = [{"type": "auth/group", "relation": "read", "wildcard": False}]
    relation.save(update_fields=["allowed_subjects"])
    reset_backend()

    # Exercise a native schema-reading check without requiring a fully composed
    # concrete model graph in this bare test host.
    with (
        override_settings(REBAC_UNIVERSAL_ADMIN_ROLE="angee/role:admin", ANGEE_REBAC_FORCE_OVERWRITE=True),
        override_system_checks([check_schema_sources]),
    ):
        with pytest.raises(SystemCheckError, match="names a permission"):
            call_command("check", verbosity=0)
        command = Command()
        apps.get_app_config("base").compose_provision(
            provision.ProvisionContext("default", command.stdout, command.stderr),
        )
        provision.run_step(command, ["check"])


@pytest.mark.django_db
@schema_changes()
def test_provision_applies_a_changed_permission_declaration_without_force(tmp_path: Path) -> None:
    """A package declaration changed since the last sync reaches an existing database through provision.

    Provision syncs without ``--force-overwrite``; a row nobody edited still takes the
    package's new declaration, so deployments never keep the policy they first installed.
    """

    config = apps.get_app_config("extcontrib")
    call_command("rebac", "sync", "--yes", verbosity=0)
    stored = SchemaPermission.objects.get(definition__resource_type="extcontrib/record", name="read")
    assert "writer" in stored.expression

    bound = Path(getattr(config, "rebac_schema", None) or declared_schema_path(config))
    schema = parse_zed(bound.read_text())
    definition = schema.get_definition("extcontrib/record")
    assert definition is not None
    schema.definitions[schema.definitions.index(definition)] = replace(definition, permissions=tuple(
        replace(permission, expression=PermRef("reader")) if permission.name == "read" else permission
        for permission in definition.permissions
    ))
    changed = tmp_path / "extcontrib.zed"
    changed.write_text(render_zed("extcontrib", schema))
    bind_rebac_schema(config, changed)
    reset_backend()

    command = Command()
    with override_settings(ANGEE_REBAC_FORCE_OVERWRITE=False):
        apps.get_app_config("base").compose_provision(
            provision.ProvisionContext("default", command.stdout, command.stderr),
        )

    stored.refresh_from_db()
    assert "writer" not in stored.expression
    assert stored.expression.strip() == "reader"


def test_failing_security_check_stops_provisioning_before_the_permission_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A security-tagged refusal, such as ``angee.iam.E001``, leaves the permission schema unsynced."""

    def refuse(app_configs: object = None, **kwargs: object) -> list[checks.CheckMessage]:
        return [checks.Error("A fragment widens a guarded permission.", id="tests.E001")]

    commands: list[str] = []
    native_call = provision.call_command

    def recording_call(command: str, *args: object, **options: object) -> object:
        commands.append(command)
        return native_call(command, *args, **options)

    monkeypatch.setattr(provision, "call_command", recording_call)
    command = Command()
    with override_system_checks([]), pytest.raises(SystemCheckError, match="tests.E001"):
        checks.register(refuse, checks.Tags.security)
        apps.get_app_config("base").compose_provision(
            provision.ProvisionContext("default", command.stdout, command.stderr),
        )
    assert commands == ["check"]


@pytest.mark.django_db
def test_graphql_check_then_schema_command_reuses_the_built_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The native check and prebuilt SDL command share discovery's completed schema build."""

    @strawberry.type
    class Query:
        value: str = "ready"

    schemas = GraphQLSchemas([])
    schemas.__dict__["parts"] = {"public": SchemaParts(query=(Query,))}
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
    with override_system_checks([check_graphql_schemas]):
        with override_settings(COMPOSE_OUTPUT_DIR=tmp_path / "runtime"):
            for relative, content in SchemaIntegration().render(None, None).items():
                target = tmp_path / "runtime" / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            call_command("check", verbosity=0)
            call_command("schema", check=True, verbosity=0)
            with pytest.raises(CommandError, match="compiler-owned"):
                call_command("schema", verbosity=0)

    # Both commands read discovery's schema: its one cached build renders the SDL.
    assert "value: String!" in (tmp_path / "runtime" / "schemas" / "public.graphql").read_text()
    assert schemas.build("public") is schemas.build("public")
