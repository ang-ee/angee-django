"""Run the shipped audience upgrade on historical accounts through Django's executor."""

from importlib import import_module, invalidate_caches

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core import checks
from django.core.management import call_command, get_commands, load_command_class
from django.db import connection, migrations
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.graph import MigrationGraph
from django.db.migrations.questioner import MigrationQuestioner
from django.db.migrations.recorder import MigrationRecorder
from django.db.migrations.state import ProjectState
from django.db.migrations.writer import MigrationWriter
from django.test import override_settings
from rebac import system_context

from angee.base.testing.migrations import project_history
from angee.iam.checks import check_audience_classification
from angee.iam.compose_migrations.iam import user_audience
from angee.iam.compose_migrations.iam.user_audience import classify_existing_accounts
from angee.iam.management.commands.makemigrations import Command


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("authoring", ["automatic", "copied"])
def test_audience_upgrade_preserves_all_existing_accounts_and_new_default(tmp_path, authoring):
    user = get_user_model()
    current = ProjectState.from_apps(apps)
    historical = current.apps.get_model("iam", "User")
    field = historical._meta.get_field("audience")
    with system_context(reason="test.audience.legacy"):
        user.objects.bulk_create([
            user(username=f"legacy-{index}", kind="service" if index % 2 else "person", is_active=index % 3 != 0)
            for index in range(503)
        ])
    before = current.clone()
    before.remove_field("iam", "user", "audience")
    graph = MigrationGraph()
    graph.add_node(("iam", "0001_initial"), migrations.Migration("0001_initial", "iam"))
    command = load_command_class(get_commands()["makemigrations"], "makemigrations")
    assert isinstance(command, Command)
    (migration,) = command.autodetector(before, current).changes(graph=graph)["iam"]
    with project_history(tmp_path) as history:
        history.start(before, "iam")
        if authoring == "automatic":
            command.verbosity, command.dry_run, command.include_header, command.scriptable = 0, False, False, False
            command.written_files = []
            command.write_migration_files({"iam": [migration]})
        else:
            history.copy("iam", user_audience, migration.name, {"0000_iam_leaf": "0001_initial"})
        invalidate_caches()
        migration = import_module(f"{history.modules['iam']}.{migration.name}").Migration(migration.name, "iam")
        assert [type(operation) for operation in migration.operations] == [migrations.AddField, migrations.RunPython]
        assert (migration.operations[1].code is classify_existing_accounts) == (authoring == "automatic")
        executor = MigrationExecutor(connection)
        with connection.schema_editor() as editor:
            editor.remove_field(historical, field)
        has_column = False
        try:
            # Native migrate checks before applying the AddField; deployment checks
            # must wait until provision, when the column and its data exist.
            assert checks.run_checks(tags=[checks.Tags.database], databases=["default"]) == []
            executor.apply_migration(before.clone(), migration)
            has_column = True
            assert set(user._base_manager.values_list("audience", flat=True)) == {"member"}
            assert user._base_manager.count() == 503
            guest = user.objects.create_user("after-upgrade")
            assert guest.audience == "guest"
            assert check_audience_classification(databases=["default"]) == []
            guest.refresh_from_db()
            assert guest.audience == "guest"
            # Old code omits the retained column entirely after an R1 code rollback.
            legacy = before.apps.get_model("iam", "User")
            legacy._base_manager.bulk_create([legacy(username="old-code-insert")])
            assert user._base_manager.get(username="old-code-insert").audience == "guest"
            executor.unapply_migration(before.clone(), migration)
            has_column = False
            assert "audience" not in {column.name for column in connection.introspection.get_table_description(
                connection.cursor(), user._meta.db_table,
            )}
        finally:
            if not has_column:
                with connection.schema_editor() as editor:
                    editor.add_field(historical, field)


@pytest.mark.django_db
def test_oauth_client_old_field_set_can_still_insert():
    state = ProjectState.from_apps(apps)
    state.remove_field("integrate", "oauthclient", "login_audience")
    legacy = state.apps.get_model("integrate", "OAuthClient")
    legacy._base_manager.bulk_create([legacy(slug="rollback-client", display_name="Rollback")])
    client = apps.get_model("integrate", "OAuthClient")._base_manager.get(slug="rollback-client")
    assert client.login_audience == "guest"


@pytest.mark.django_db(transaction=True)
def test_classification_guard_detects_skipped_backfill_and_preserves_legitimate_guests(tmp_path):
    users = get_user_model()
    assert check_audience_classification(databases=["default"]) == []
    users.objects.create_user("inactive", is_active=False)
    users.objects.create_user("inactive-member", is_active=False, audience="member")
    users.objects.ensure_service_user(username="service", name="Service")
    assert check_audience_classification(databases=["default"]) == []
    person = users.objects.create_user("unclassified-active")
    users.objects.create_user("explicit-guest")
    current = ProjectState.from_apps(apps)
    before = current.clone()
    before.remove_field("iam", "user", "audience")
    with project_history(tmp_path) as history, override_settings(ANGEE_IAM_INITIAL_GUESTS=["explicit-guest"]):
        history.start(before, "iam")
        errors = checks.run_checks(
            tags=[checks.Tags.database], databases=["default"], include_deployment_checks=True,
        )
        assert [error.id for error in errors] == ["angee.iam.E007"]
        assert "No active person account is a member" in errors[0].msg
        assert "Preserve legitimate guests" in errors[0].hint
        assert "do not rerun the blanket backfill" in errors[0].hint
        # A plain, already-generated AddField is not evidence of classification.
        skipped = migrations.Migration("0002_skipped", "iam")
        skipped.dependencies = [("iam", "0001_initial")]
        skipped.operations = [migrations.AddField("user", "audience", users._meta.get_field("audience").clone())]
        (history.folder / "iam" / "0002_skipped.py").write_text(MigrationWriter(skipped).as_string())
        invalidate_caches()
        MigrationRecorder(connection).record_applied("iam", skipped.name)
        assert check_audience_classification(databases=["default"])
        # The deployment refusal must not prevent migrate from applying repair.
        assert checks.run_checks(tags=[checks.Tags.database], databases=["default"]) == []
        correction = migrations.Migration("0003_classify", "iam")
        correction.dependencies = [("iam", skipped.name)]
        correction.operations = [migrations.RunPython(classify_existing_accounts, migrations.RunPython.noop)]
        (history.folder / "iam" / "0003_classify.py").write_text(MigrationWriter(correction).as_string())
        invalidate_caches()
        history.migrate("iam", correction.name)
        assert users._base_manager.get(pk=person.pk).audience == "member"
        assert users._base_manager.get(username="explicit-guest").audience == "guest"
        users.objects.create_user("legitimate-later-guest")
        assert check_audience_classification(databases=["default"]) == []


@pytest.mark.django_db(transaction=True)
def test_initial_classification_survives_readoption(tmp_path):
    current = ProjectState.from_apps(apps)
    generated = Command.autodetector(ProjectState(), current, MigrationQuestioner({"ask_initial": True})).changes(
        graph=MigrationGraph(), convert_apps={label for label, _model in current.models}, trim_to_apps={"iam"},
    )
    command = Command()
    command.verbosity, command.dry_run, command.include_header, command.scriptable = 0, True, False, False
    command.written_files = []
    command.write_migration_files(generated)
    initialization = [operation for migration in generated["iam"] for operation in migration.operations
                      if isinstance(operation, migrations.RunPython)]
    assert len(initialization) == 1 and initialization[0].code is classify_existing_accounts
    users = get_user_model()
    adopted = users.objects.create_user("adopted-unclassified")
    with project_history(tmp_path) as history:
        # A schema-only initial that already contains audience is still not classification.
        history.start(current, "iam")
        assert check_audience_classification(databases=["default"])
        initializer = migrations.Migration("0002_initialize_audience", "iam")
        initializer.dependencies = [("iam", "0001_initial")]
        initializer.operations = initialization
        (history.folder / "iam" / f"{initializer.name}.py").write_text(MigrationWriter(initializer).as_string())
        invalidate_caches()
        history.migrate("iam", initializer.name)
        assert users._base_manager.get(pk=adopted.pk).audience == "member"
        guest = users.objects.create_user("fresh-guest")
        assert check_audience_classification(databases=["default"]) == []
        # Re-adoption replaces missing migration files with a schema-only initial
        # and removes the old recorder rows, but must preserve account tiers.
        for name in ("0001_initial", initializer.name):
            (history.folder / "iam" / f"{name}.py").unlink()
        invalidate_caches()
        call_command("makemigrations", "iam", adopt=True, verbosity=0)
        assert history.applied("iam", "0001_adopted")
        assert not history.applied("iam", initializer.name)
        migration = MigrationExecutor(connection).loader.disk_migrations["iam", "0001_adopted"]
        assert not any(isinstance(operation, migrations.RunPython) for operation in migration.operations)
        assert check_audience_classification(databases=["default"]) == []
        assert users._base_manager.get(pk=adopted.pk).audience == "member"
        assert users._base_manager.get(pk=guest.pk).audience == "guest"
