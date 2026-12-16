"""The additive release on real composed models and SQLite, including old-code writes."""

from copy import deepcopy
from importlib import import_module
from itertools import count

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core import checks
from django.core.management import call_command
from django.db import connection, migrations, models
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.graph import MigrationGraph
from django.db.migrations.questioner import MigrationQuestioner
from django.db.migrations.state import ModelState, ProjectState
from django.db.migrations.writer import MigrationWriter
from django.test import TransactionTestCase
from django.utils import timezone
from rebac import generic_target
from rebac.resources import model_resource_type

from angee.base.rebac_schema import declared_rebac_definition
from tests.r1_schema_snapshot import APP_MODELS, MODELS

APPS = ('tags', 'storage', 'messaging', 'extraction', 'projects', 'proposals')
EMPTY_MODELS = ('storage.Blob', 'projects.Activity', 'proposals.Call', 'proposals.Note')
BINDINGS = (
    'messaging.Thread', 'messaging.Message', 'messaging.Part', 'messaging.Reaction',
    'messaging.Recipient', 'messaging.MessageEdge', 'messaging.ThreadFollower', 'messaging.ThreadAttachment',
    'storage.File', 'extraction.ExtractionLineage', 'extraction.Extraction', 'extraction.ExtractionSource',
    'extraction.ExtractionPage', 'extraction.ExtractionPart', 'tags.TagAssignment', 'projects.Activity',
)


def release_state(current):
    """Overlay independent release-time declarations, keeping later changes out of the R1 proof."""

    state = current.clone()
    for label, name in tuple(state.models):
        if label in APP_MODELS and name not in APP_MODELS[label]:
            state.remove_model(label, name)
    for (label, _name), values in MODELS.items():
        state.add_model(ModelState(label, *deepcopy(values)))
    return state


def change_schema(before, after):
    """Use native autodetected operations to host the frozen release in this disposable database."""

    changes = MigrationAutodetector(
        before.clone(), after.clone(),
        MigrationQuestioner(defaults={'ask_initial': True}),
    ).changes(graph=MigrationGraph())
    graph = MigrationGraph()
    for label, items in changes.items():
        for migration in items:
            graph.add_node((label, migration.name), migration)
    for key, migration in graph.nodes.items():
        for dependency in migration.dependencies:
            if dependency in graph.nodes:
                graph.add_dependency(migration, key, dependency)
    before = before.clone()
    applied = set()
    transitions = []
    for leaf in graph.leaf_nodes():
        for key in graph.forwards_plan(leaf):
            if key not in applied:
                transitions.append((graph.nodes[key], before.clone()))
                with connection.schema_editor() as editor:
                    before = graph.nodes[key].apply(before, editor)
                applied.add(key)
    return transitions


def release_migrations():
    return [
        import_module(f'angee.{label}.compose_migrations.{label}.r1_schema').Migration('0099_r1_schema', label)
        for label in APPS
    ]


def previous_state(current, upgrades):
    """Remove only the additions the release declares, including native history columns."""
    state = current.clone()
    for migration in reversed(upgrades):
        for operation in reversed(migration.operations):
            if isinstance(operation, migrations.AddIndex):
                state.remove_index(migration.app_label, operation.model_name, operation.index.name)
            elif isinstance(operation, migrations.AddField):
                state.remove_field(migration.app_label, operation.model_name, operation.name)
            elif isinstance(operation, migrations.CreateModel):
                state.remove_model(migration.app_label, operation.name_lower)
            else:
                raise AssertionError(f'R1 must contain schema additions alone: {operation!r}')
    return state


class HistoricalRows:
    """Minimal historical fixtures; historical models execute no current writers or signals."""

    def __init__(self, state):
        self.apps = state.apps
        self.sequence = count(1)

    def insert(self, label, **values):
        model = self.apps.get_model(label)
        serial = next(self.sequence)
        for field in model._meta.local_fields:
            if (
                field.attname in values or field.name in values
                or isinstance(field, models.AutoField) or field.generated
            ):
                continue
            if getattr(field, 'auto_now', False) or getattr(field, 'auto_now_add', False):
                values[field.attname] = timezone.now()
            elif field.has_default() or field.null:
                continue
            elif isinstance(field, models.ForeignKey):
                target = field.remote_field.model
                row = self.insert(target._meta.label)
                values[field.attname] = getattr(row, field.target_field.attname)
            elif isinstance(field, models.DateTimeField):
                values[field.attname] = timezone.now()
            elif isinstance(field, models.DateField):
                values[field.attname] = timezone.localdate()
            elif isinstance(field, models.JSONField):
                values[field.attname] = {}
            elif isinstance(field, (models.IntegerField, models.FloatField, models.DecimalField)):
                values[field.attname] = serial
            elif isinstance(field, models.BooleanField):
                values[field.attname] = False
            elif field.choices:
                values[field.attname] = next(iter(field.flatchoices))[0]
            else:
                values[field.attname] = f'r1-{serial}'[:field.max_length] if field.max_length else f'r1-{serial}'
        row = model(**values)
        row.save_base(raw=True, force_insert=True)
        return row

    def affected(self):
        file = self.insert('storage.File')
        extraction = self.insert('extraction.Extraction', file_id=file.pk)
        source = self.insert('extraction.ExtractionSource', extraction_id=extraction.pk, file_id=file.pk)
        rows = [file, extraction, source]
        rows.extend((
            self.insert('extraction.ExtractionPage', extraction_id=extraction.pk, source_id=source.pk),
            self.insert(
                'extraction.ExtractionPart', extraction_id=extraction.pk, source_id=source.pk, carrier_file_id=file.pk,
            ),
        ))
        existing = {row._meta.label_lower for row in rows}
        for migration in release_migrations():
            for name in sorted({op.model_name for op in migration.operations if isinstance(op, migrations.AddField)}):
                label = f'{migration.app_label}.{name}'
                if label not in existing:
                    rows.append(self.insert(label))
        return rows


class R1SchemaTests(TransactionTestCase):
    """R1 remains reversible; the live models now expose their activated parent policies."""

    def test_migrations_match_composer_and_support_rollback_inserts(self):
        upgrades = release_migrations()
        live = ProjectState.from_apps(apps)
        current = release_state(live)
        before = previous_state(current, upgrades)
        expected = before.clone()
        graph = MigrationGraph()
        for upgrade in upgrades:
            for label, leaf in upgrade.dependencies:
                if leaf.startswith('0000_'):
                    self.assertEqual(leaf, f'0000_{label}_leaf')
            graph.add_node((upgrade.app_label, '0001_initial'), migrations.Migration('0001_initial', upgrade.app_label))
            expected = upgrade.mutate_state(expected)
        # Native autodetection verifies the frozen templates describe the composed
        # additions exactly; no RunPython, removal, or unrelated schema alteration.
        self.assertEqual(MigrationAutodetector(expected.clone(), current.clone()).changes(graph=graph), {})
        detected = MigrationAutodetector(before.clone(), current.clone()).changes(graph=graph)
        for upgrade in upgrades:
            operations = [op for migration in detected[upgrade.app_label] for op in migration.operations]
            self.assertEqual(
                MigrationWriter.serialize(operations)[0], MigrationWriter.serialize(upgrade.operations)[0],
            )

        executor = MigrationExecutor(connection)
        present = set(APPS)
        transitions = change_schema(live, current)
        try:
            for upgrade in reversed(upgrades):
                executor.unapply_migration(before.clone(), upgrade)
                present.remove(upgrade.app_label)
            old_rows = HistoricalRows(before)
            original = old_rows.affected()
            snapshots = {(row._meta.label_lower, row.pk): row.__dict__.copy() for row in original}
            for upgrade in upgrades:
                executor.apply_migration(before.clone(), upgrade)
                present.add(upgrade.app_label)
            self.assert_old_rows(original, snapshots)
            # These models have no knowledge of any new column, exactly like
            # pre-release code running after an R1 code rollback.
            omitted = old_rows.affected()
            self.assert_defaults(original + omitted, upgrades, current.apps)
            for label in EMPTY_MODELS:
                self.assertEqual(current.apps.get_model(label)._base_manager.count(), 0, label)
            for upgrade in reversed(upgrades):
                executor.unapply_migration(before.clone(), upgrade)
                present.remove(upgrade.app_label)
            self.assert_old_rows(original, snapshots)
            tables = set(connection.introspection.table_names())
            for label in EMPTY_MODELS:
                self.assertNotIn(current.apps.get_model(label)._meta.db_table, tables)
            for upgrade in upgrades:
                for operation in upgrade.operations:
                    if isinstance(operation, migrations.AddField):
                        model = before.apps.get_model(upgrade.app_label, operation.model_name)
                        with connection.cursor() as cursor:
                            columns = connection.introspection.get_table_description(cursor, model._meta.db_table)
                        released = current.apps.get_model(upgrade.app_label, operation.model_name)
                        field = released._meta.get_field(operation.name)
                        self.assertNotIn(field.column, {column.name for column in columns})
        finally:
            # TransactionTestCase's flush and following tests see the current schema.
            for upgrade in upgrades:
                if upgrade.app_label not in present:
                    executor.apply_migration(before.clone(), upgrade)
            # The old-code fixtures can omit fields required by later releases.
            # Flush them before restoring today's non-null columns.
            call_command('flush', interactive=False, inhibit_post_migrate=True, verbosity=0)
            for migration, state in reversed(transitions):
                with connection.schema_editor() as editor:
                    migration.unapply(state, editor)

    def assert_old_rows(self, rows, snapshots):
        for row in rows:
            row.refresh_from_db()
            for field in row._meta.concrete_fields:
                self.assertEqual(getattr(row, field.attname), snapshots[row._meta.label_lower, row.pk][field.attname])

    def assert_defaults(self, rows, upgrades, registry):
        for upgrade in upgrades:
            for operation in upgrade.operations:
                if not isinstance(operation, migrations.AddField):
                    continue
                self.assertTrue(operation.field.has_db_default())
                model = registry.get_model(upgrade.app_label, operation.model_name)
                ids = [row.pk for row in rows if row._meta.label_lower == model._meta.label_lower]
                self.assertTrue(ids, model._meta.label)
                expected = 'private' if operation.name == 'visibility' else None
                self.assertEqual(
                    list(model._base_manager.filter(pk__in=ids).order_by('pk').values_list(operation.name, flat=True)),
                    [expected] * len(ids),
                )

    def test_canonical_bindings_and_existing_record_edges(self):
        state = ProjectState.from_apps(apps)
        fixtures = HistoricalRows(state)
        stored = fixtures.insert('messaging.Channel')
        channel = apps.get_model('messaging.Channel')._base_manager.get(pk=stored.pk)
        target = generic_target(channel)
        integration = apps.get_model('integrate.Integration')
        self.assertEqual(target.content_type, ContentType.objects.get_for_model(integration))
        for label in BINDINGS:
            name = 'parent'
            with self.subTest(model=label):
                model = apps.get_model(label)
                values = target.lookups(model, name)
                # Historical fixture creation writes the canonical pair verbatim;
                # the live GFK then resolves the persisted identity, not its MTI child.
                values = {f'{key}_id' if key.endswith('content_type') else key: (
                    value.pk if key.endswith('content_type') else value
                ) for key, value in values.items()}
                if label == 'extraction.Extraction':
                    values['file_id'] = fixtures.insert('storage.File').pk
                elif label == 'extraction.ExtractionSource':
                    values['file_id'] = fixtures.insert('storage.File').pk
                    values['extraction_id'] = fixtures.insert('extraction.Extraction', file_id=values['file_id']).pk
                elif label in ('extraction.ExtractionPage', 'extraction.ExtractionPart'):
                    file = fixtures.insert('storage.File')
                    extraction = fixtures.insert('extraction.Extraction', file_id=file.pk)
                    values.update(extraction_id=extraction.pk, source_id=fixtures.insert(
                        'extraction.ExtractionSource', file_id=file.pk, extraction_id=extraction.pk,
                    ).pk)
                row = fixtures.insert(label, **values)
                loaded = model._base_manager.get(pk=row.pk)
                resolved = getattr(loaded, name)
                self.assertIs(type(resolved), integration)
                self.assertEqual(resolved.pk, channel.pk)
                pointer = model._meta.get_field(name)
                self.assertIn([pointer.ct_field, pointer.fk_field], [index.fields for index in model._meta.indexes])
        for label, name in (
            ('messaging.ThreadAttachment', 'target'), ('tags.TagAssignment', 'target'),
            ('extraction.ExtractionSource', 'record'),
        ):
            self.assertEqual(apps.get_model(label).record_ref_field().name, name)

    def test_activated_models_declare_their_current_policy(self):
        for label, resource in (
            ('storage.Blob', None), ('extraction.ExtractionLineage', None), ('projects.Activity', 'projects/activity'),
            ('proposals.Call', 'proposals/call'), ('proposals.Note', 'proposals/note'),
        ):
            model = apps.get_model(label)
            self.assertEqual(model_resource_type(model), resource)
            self.assertEqual(declared_rebac_definition(model) is not None, resource is not None)
            self.assertEqual(model._base_manager.count(), 0)
        errors = [issue for issue in checks.run_checks(databases=[]) if issue.level >= checks.ERROR]
        self.assertEqual(errors, [])
