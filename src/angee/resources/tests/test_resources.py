"""Tests for resource declarations, ordering, fetching, and loading."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml
from django.apps import AppConfig, apps
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import IntegrityError, connection, models, transaction
from django.test.utils import CaptureQueriesContext
from import_export.results import Result, RowResult
from rebac import system_context
from rebac.errors import MissingActorError
from rebac.testing import install_schema
from tests.conftest import make_addon
from tests.tables import model_tables

from angee.base.models.base import AngeeModel
from angee.base.testing.fixtures import prime_content_types
from angee.base.testing.queries import statement_startswith
from angee.projects.testing.models import ActivityType, Task
from angee.resources.entries import EntryGraph, GrantGroup, GrantRow, LoadResult, ResourceEntry
from angee.resources.exceptions import ResourceLoadError
from angee.resources.grants import _grant_tuples, materialize_grant_groups
from angee.resources.loader import AngeeResource, build_resource
from angee.resources.mixins import ResourceLoadMixin
from angee.resources.models import Resource
from angee.resources.testing.models import ContentTypeRow
from angee.resources.testing.models import Resource as ResourceLedger
from angee.resources.tiers import ResourceTier
from angee.resources.widgets import (
    ContentTypeForeignKeyWidget,
    ContentTypeManyToManyWidget,
    XrefForeignKeyWidget,
    XrefManyToManyWidget,
    XrefWidgetMixin,
    resolve_ledger_xref,
    resolve_xref,
)


def addon(
    tmp_path: Path,
    *,
    name: str = "tests.resource_addon",
    label: str = "resource_addon",
    manifest: Mapping[str, tuple[Mapping[str, Any], ...]] | None = None,
) -> AppConfig:
    """Return a resource addon rooted at ``tmp_path``."""

    config = make_addon(name=name, label=label, path=tmp_path, resources=dict(manifest or {}))
    return config


def entry(
    tmp_path: Path,
    declaration: dict[str, Any],
    *,
    tier: str = "master",
    owner: AppConfig | None = None,
) -> ResourceEntry:
    """Return a resource entry for one declaration mapping."""

    return ResourceEntry.from_declaration(
        owner or addon(tmp_path),
        tier,
        declaration,
    )


def test_load_result_counts_import_export_totals() -> None:
    """Load accounting delegates row-type counts to django-import-export."""

    result = Result()
    result.totals[RowResult.IMPORT_TYPE_NEW] = 2
    result.totals[RowResult.IMPORT_TYPE_UPDATE] = 3
    result.totals[RowResult.IMPORT_TYPE_SKIP] = 5

    counted = LoadResult(created=1, updated=1, skipped=1).with_result(result)

    assert counted == LoadResult(created=3, updated=4, skipped=6)


def test_resource_condition_q_evaluator_supported_lookup_set(tmp_path: Path) -> None:
    """Resource adoption conditions intentionally support exact/isnull on concrete fields."""

    class ConditionThing(AngeeModel):
        """Model used to exercise resource adoption condition matching."""

        name = models.CharField(max_length=40)
        status = models.CharField(max_length=40, default="active")
        flag = models.CharField(max_length=40, blank=True, null=True)

        class Meta:
            """Django model options for the condition-matching test model."""

            app_label = "base"

    class ConditionLedger(Resource):
        """Concrete resource ledger for condition-matching tests."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    resource = build_resource(
        ConditionThing,
        entry(tmp_path, {"path": "resources/010_base.conditionthing.csv"}),
        ledger_model=ConditionLedger,
        addon_aliases={},
    )
    row = {"_xref": "one", "name": "api-key", "status": "active"}

    assert resource._row_matches_condition(
        row,
        models.Q(flag__isnull=True) & models.Q(status__exact="active") & ~models.Q(name__exact="blocked"),
    )
    assert resource._row_matches_condition(row, models.Q(status="active"))
    with pytest.raises(ImproperlyConfigured, match="lookup 'name__icontains' is not supported"):
        resource._row_matches_condition(row, models.Q(name__icontains="api"))
    with pytest.raises(ImproperlyConfigured, match="adopt conditions require field lookups or Q nodes"):
        resource._row_matches_condition(row, models.Q(models.Value(True)))


def test_resource_entry_reads_structured_rows_and_fields(
    tmp_path: Path,
) -> None:
    """YAML resources can declare a model and field envelope."""

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "notes.yaml").write_text(
        "_meta:\n  model: base.ImportNote\nrows:\n  - _xref: n1\n    fields:\n      title: First\n",
        encoding="utf-8",
    )

    rows = entry(
        tmp_path,
        {"path": "resources/notes.yaml"},
    ).read_groups()

    assert len(rows) == 1
    assert rows[0].model_label == "base.ImportNote"
    assert rows[0].dataset["_xref"] == ["n1"]
    assert rows[0].dataset.dict[0] == {"_xref": "n1", "title": "First"}


def test_resource_entry_rejects_reserved_keys_in_structured_fields(
    tmp_path: Path,
) -> None:
    """Structured field envelopes cannot override loader-owned keys."""

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "notes.yaml").write_text(
        "_meta:\n  model: base.ImportNote\nrows:\n  - _xref: n1\n    fields:\n      _xref: n2\n      title: First\n",
        encoding="utf-8",
    )

    with pytest.raises(ImproperlyConfigured, match="reserved keys: _xref"):
        entry(
            tmp_path,
            {"path": "resources/notes.yaml"},
        ).read_groups()


def test_resource_entry_allows_model_field_in_structured_fields(
    tmp_path: Path,
) -> None:
    """`model` is a real field name under an explicit `fields:` (label lives in `_meta`)."""

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "agents.yaml").write_text(
        "_meta:\n  model: base.ImportNote\nrows:\n  - _xref: a1\n    fields:\n      model: notes.model_x\n",
        encoding="utf-8",
    )

    rows = entry(tmp_path, {"path": "resources/agents.yaml"}).read_groups()

    assert rows[0].model_label == "base.ImportNote"
    assert rows[0].dataset.dict[0] == {"_xref": "a1", "model": "notes.model_x"}


def test_resource_entry_rejects_model_conflicts(tmp_path: Path) -> None:
    """File metadata cannot disagree with the entry model."""

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "data.yaml").write_text(
        "_meta:\n  model: base.Other\nrows:\n  - _xref: a\n",
        encoding="utf-8",
    )

    with pytest.raises(ResourceLoadError, match="model conflict"):
        entry(
            tmp_path,
            {"path": "resources/data.yaml", "model": "base.ImportNote"},
        ).read_groups()


def test_resource_entry_rejects_unsupported_formats(tmp_path: Path) -> None:
    """Only text formats owned by the resource loader are accepted."""

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "data.xlsx").write_bytes(b"binary")

    with pytest.raises(ImproperlyConfigured, match="unsupported format"):
        entry(tmp_path, {"path": "resources/data.xlsx"}).read_groups()


def test_entry_graph_respects_same_and_cross_addon_dependencies(
    tmp_path: Path,
) -> None:
    """Dependency edges order resources across selected addons."""

    upstream_addon = addon(tmp_path, name="tests.upstream", label="upstream")
    downstream_addon = addon(
        tmp_path,
        name="tests.downstream",
        label="downstream",
    )
    first = ResourceEntry.from_declaration(
        upstream_addon,
        "master",
        {"path": "a.csv"},
    )
    second = ResourceEntry.from_declaration(
        downstream_addon,
        "master",
        {"path": "b.csv", "depends_on": ("upstream:a.csv",)},
    )
    third = ResourceEntry.from_declaration(
        downstream_addon,
        "master",
        {"path": "c.csv", "depends_on": ("b.csv",)},
    )

    ordered = EntryGraph.from_entries([third, second, first]).ordered()

    assert [item.source for item in ordered] == ["a.csv", "b.csv", "c.csv"]


def test_resource_entry_uses_normalized_dependency_tuple(
    tmp_path: Path,
) -> None:
    """Resource entries consume dependency tuples normalized by AppConfig."""

    resource_entry = ResourceEntry.from_declaration(
        addon(tmp_path),
        "master",
        {"path": "b.csv", "depends_on": ("a.csv",)},
    )

    assert resource_entry.depends_on == ("a.csv",)


def test_resource_tiers_include_prerequisites() -> None:
    """Selecting a later tier also selects the earlier tiers it builds on."""

    assert ResourceTier.with_prerequisites(["master"]) == ("master",)
    assert ResourceTier.with_prerequisites(["install"]) == ("master", "install")
    assert ResourceTier.with_prerequisites(["demo"]) == ("master", "install", "demo")
    assert ResourceTier.with_prerequisites(["demo", "master"]) == ("master", "install", "demo")


def test_resource_entries_exclude_settings_declared_entry(tmp_path: Path, settings: Any) -> None:
    """Resource selection can omit one project-excluded entry without dropping its tier siblings."""

    class SelectionLedger(Resource):
        """Concrete resource ledger for entry selection tests."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    owner = addon(
        tmp_path,
        name="angee.iam",
        label="iam",
        manifest={
            "master": (),
            "install": (),
            "demo": (
                {"path": 'demo/010_iam.user.yaml', "adopt": "username"},
                {"path": 'demo/020_iam.directory_wildcard_reader.yaml', "kind": "grants"},
            ),
        },
    )
    settings.ANGEE_RESOURCE_EXCLUDED_ENTRIES = ("angee.iam:resources/demo/020_iam.directory_wildcard_reader.yaml",)

    entries = SelectionLedger.objects._entries_for((owner,), tiers=[Resource.Tier.DEMO])

    assert [item.source for item in entries] == ["resources/demo/010_iam.user.yaml"]


def test_resource_entries_reject_malformed_exclusion_setting(settings: Any) -> None:
    """A malformed resource exclusion setting fails before resource files are read."""

    class SelectionValidationLedger(Resource):
        """Concrete resource ledger for entry exclusion validation tests."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    settings.ANGEE_RESOURCE_EXCLUDED_ENTRIES = ("resources/demo/020_iam.directory_wildcard_reader.yaml",)

    with pytest.raises(ImproperlyConfigured, match="ANGEE_RESOURCE_EXCLUDED_ENTRIES"):
        SelectionValidationLedger.objects._entries_for((), tiers=[Resource.Tier.DEMO])


def test_entry_graph_detects_cycles(tmp_path: Path) -> None:
    """Dependency cycles fail before any rows load."""

    owner = addon(tmp_path)
    first = ResourceEntry.from_declaration(
        owner,
        "master",
        {"path": "a.csv", "depends_on": ("b.csv",)},
    )
    second = ResourceEntry.from_declaration(
        owner,
        "master",
        {"path": "b.csv", "depends_on": ("a.csv",)},
    )

    with pytest.raises(ResourceLoadError, match="cycle"):
        EntryGraph.from_entries([first, second]).ordered()


def test_path_source_materializes_to_the_addon_file(tmp_path: Path) -> None:
    """The built-in ``path`` source materializes to the addon-relative local file."""

    owner = addon(tmp_path)
    resource_entry = ResourceEntry.from_declaration(owner, "master", {"path": "data/users.csv"})

    assert resource_entry.source_key == "path"
    assert resource_entry.source == "data/users.csv"
    assert resource_entry.materialize() == Path(owner.path) / "data/users.csv"


def test_entry_requires_exactly_one_registered_source(tmp_path: Path) -> None:
    """A declaration must name exactly one configured source key."""

    owner = addon(tmp_path)
    with pytest.raises(ImproperlyConfigured, match="exactly one source"):
        ResourceEntry.from_declaration(owner, "master", {"model": "base.ImportNote"})


def test_unregistered_source_key_uses_shared_registry_error(tmp_path: Path) -> None:
    """Materializing an unknown source reports the configured registry keys."""

    unknown = ResourceEntry(addon=addon(tmp_path), tier="master", source_key="ipfs", source_value="x")
    with pytest.raises(ImproperlyConfigured, match="No impl for key 'ipfs'.*known: path, url"):
        unknown.materialize()


def test_resource_unique_constraint_is_addon_xref_pair() -> None:
    """The ledger identity is the source addon and row xref."""

    constraints = {
        constraint.name: constraint
        for constraint in Resource.Meta.constraints
        if isinstance(constraint, models.UniqueConstraint)
    }

    assert constraints["%(app_label)s_%(class)s_addon_xref"].fields == (
        "source_addon",
        "xref",
    )


@pytest.mark.django_db(transaction=True)
def test_resolve_xref_accepts_addon_label_alias() -> None:
    """A label-form xref resolves to the canonical addon ledger row."""

    class ResolveExactTarget(models.Model):
        """Target model resolved by exact xref tests."""

        name = models.CharField(max_length=40)

        class Meta:
            """Django model options for the test model."""

            app_label = "base"

    class ResolveExactLedger(Resource):
        """Ledger model without the production uniqueness constraint."""

        source_addon = models.CharField(max_length=200)
        xref = models.CharField(max_length=160)
        target_model = models.CharField(max_length=120)
        target_id = models.CharField(max_length=120, blank=True, default="")

        class Meta:
            """Django model options for the test ledger."""

            app_label = "base"

    with model_tables((ResolveExactTarget, ResolveExactLedger)):
        target = ResolveExactTarget._default_manager.create(name="target")
        with system_context(reason="test.resources.ledger_seed"):
            ResolveExactLedger.objects.create(
                tier=Resource.Tier.MASTER,
                source_addon="tests.resource_addon",
                xref="target",
                target_model="base.ResolveExactTarget",
                target_id=str(target.pk),
            )

        with system_context(reason="test.resources.xref_resolution"):
            resolved = resolve_xref(
                "resource_addon.target",
                ResolveExactLedger,
                {
                    "resource_addon": "tests.resource_addon",
                    "tests.resource_addon": "tests.resource_addon",
                },
            )

        assert resolved == target


@pytest.mark.django_db(transaction=True)
def test_resolve_xref_reports_ambiguous_source_rows() -> None:
    """Duplicate addon/xref ledger rows fail before choosing a target."""

    class ResolveAmbiguousTargetA(models.Model):
        """First target model for ambiguous xref tests."""

        name = models.CharField(max_length=40)

        class Meta:
            """Django model options for the test model."""

            app_label = "base"

    class ResolveAmbiguousTargetB(models.Model):
        """Second target model for ambiguous xref tests."""

        name = models.CharField(max_length=40)

        class Meta:
            """Django model options for the test model."""

            app_label = "base"

    class ResolveAmbiguousLedger(Resource):
        """Ledger model without the production uniqueness constraint."""

        source_addon = models.CharField(max_length=200)
        xref = models.CharField(max_length=160)
        target_model = models.CharField(max_length=120)
        target_id = models.CharField(max_length=120, blank=True, default="")

        class Meta:
            """Django model options for the test ledger."""

            app_label = "base"

    with model_tables((ResolveAmbiguousTargetA, ResolveAmbiguousTargetB, ResolveAmbiguousLedger)):
        first = ResolveAmbiguousTargetA._default_manager.create(name="first")
        second = ResolveAmbiguousTargetB._default_manager.create(name="second")
        with system_context(reason="test.resources.ledger_seed"):
            ResolveAmbiguousLedger.objects.create(
                tier=Resource.Tier.MASTER,
                source_addon="tests.resource_addon",
                xref="shared",
                target_model="base.ResolveAmbiguousTargetA",
                target_id=str(first.pk),
            )
            ResolveAmbiguousLedger.objects.create(
                tier=Resource.Tier.MASTER,
                source_addon="tests.resource_addon",
                xref="shared",
                target_model="base.ResolveAmbiguousTargetB",
                target_id=str(second.pk),
            )

        with pytest.raises(ValueError, match="ambiguous xref"):
            with system_context(reason="test.resources.xref_resolution"):
                resolve_xref(
                    "tests.resource_addon.shared",
                    ResolveAmbiguousLedger,
                    {"tests.resource_addon": "tests.resource_addon"},
                )


@pytest.mark.django_db(transaction=True)
def test_resolve_ledger_xref_binds_ledger_and_app_registry_aliases() -> None:
    """The loader owns persona lookup: ledger + app-registry aliases in one call.

    A demo-seed hook resolves ``<addon>.<xref>`` by the same alias convention the
    loader builds per addon — the installed app's canonical name resolves from both
    its dotted name and its short label — so the persona-lookup logic lives once
    here, not copied byte-for-byte into every ``after_resource_load`` donor.
    """

    class LedgerXrefTarget(models.Model):
        """Target row a ledger xref points at."""

        name = models.CharField(max_length=40)

        class Meta:
            """Django model options for the test target model."""

            app_label = "base"

    ledger = apps.get_model("resources", "Resource")
    with model_tables((LedgerXrefTarget,)), system_context(reason="test ledger xref registry aliases"):
        target = LedgerXrefTarget._default_manager.create(name="alice")
        ledger.objects.create(
            tier=Resource.Tier.MASTER,
            source_addon="angee.resources",
            xref="user_alice",
            target_model="base.LedgerXrefTarget",
            target_id=str(target.pk),
        )

        # ``resources`` is the short label of the ``angee.resources`` app, so the
        # app-registry alias map resolves the label form to the canonical addon name.
        assert resolve_ledger_xref("resources.user_alice") == target
        assert resolve_ledger_xref("resources.user_alice", model=LedgerXrefTarget) == target
        assert ledger.objects.resolve("resources.user_alice", model=LedgerXrefTarget) == target
        with pytest.raises(ValueError, match="not contenttypes.ContentType"):
            ledger.objects.resolve("resources.user_alice", model=ContentType)
        assert resolve_ledger_xref("resources.user_alice", model=ContentType) is None
        # An unresolved handle is a graceful ``None``, never a raise.
        assert resolve_ledger_xref("resources.user_missing") is None
        assert resolve_ledger_xref("no_such_addon.user_alice") is None


@pytest.mark.django_db(transaction=True)
def test_xref_widgets_resolve_mti_descendant_to_parent_fk() -> None:
    """An xref on an MTI child resolves a foreign key / m2m to its parent (F-d).

    Mirrors the production shape ``parties.Party`` (MTI parent) ← a
    ``parties.Organization`` (materialized child) xref: a ``runtime = True``
    child shares its parent's primary key, so binding it to a ``Party`` relation
    is valid. The guard still fails fast on a genuinely unrelated type and never
    reaches *downward* from a parent xref to a child-bound relation.
    """

    class XrefMtiParent(models.Model):
        """MTI parent standing in for ``parties.Party``."""

        name = models.CharField(max_length=40)

        class Meta:
            """Django model options for the MTI parent test model."""

            app_label = "base"

    class XrefMtiChild(XrefMtiParent):
        """MTI child standing in for ``parties.Organization``."""

        detail = models.CharField(max_length=40, blank=True, default="")

        class Meta:
            """Django model options for the MTI child test model."""

            app_label = "base"

    class XrefMtiPeer(models.Model):
        """Unrelated model proving the fail-fast guard still bites."""

        name = models.CharField(max_length=40)

        class Meta:
            """Django model options for the unrelated peer test model."""

            app_label = "base"

    class XrefMtiLedger(Resource):
        """Ledger model without the production uniqueness constraint."""

        source_addon = models.CharField(max_length=200)
        xref = models.CharField(max_length=160)
        target_model = models.CharField(max_length=120)
        target_id = models.CharField(max_length=120, blank=True, default="")

        class Meta:
            """Django model options for the test ledger."""

            app_label = "base"

    aliases = {"tests.resource_addon": "tests.resource_addon"}

    def _bind(widget: Any) -> Any:
        widget.ledger_model = XrefMtiLedger
        widget.addon_aliases = aliases
        return widget

    with model_tables((XrefMtiParent, XrefMtiChild, XrefMtiPeer, XrefMtiLedger)):
        child = XrefMtiChild._default_manager.create(name="Acme", detail="org")
        peer = XrefMtiPeer._default_manager.create(name="Nope")
        parent_row = XrefMtiParent._default_manager.create(name="Bare")
        for xref, target in (
            ("acme", "base.XrefMtiChild"),
            ("nope", "base.XrefMtiPeer"),
            ("bare", "base.XrefMtiParent"),
        ):
            with system_context(reason="test.resources.ledger_seed"):
                XrefMtiLedger.objects.create(
                    tier=Resource.Tier.MASTER,
                    source_addon="tests.resource_addon",
                    xref=xref,
                    target_model=target,
                    target_id=str({"acme": child, "nope": peer, "bare": parent_row}[xref].pk),
                )

        parent_fk = _bind(XrefForeignKeyWidget(model=XrefMtiParent))
        parent_m2m = _bind(XrefManyToManyWidget(model=XrefMtiParent))

        # The FK/M2M to the MTI parent accepts the child xref (the F-d fix).
        with system_context(reason="test.resources.xref_resolution"):
            assert parent_fk.clean("tests.resource_addon.acme") == child
        with system_context(reason="test.resources.xref_resolution"):
            assert parent_m2m.clean("tests.resource_addon.acme") == [child]

        # A genuinely unrelated xref still fails fast.
        with pytest.raises(ValueError, match="not base.XrefMtiParent"):
            with system_context(reason="test.resources.xref_resolution"):
                parent_fk.clean("tests.resource_addon.nope")

        # A parent-only xref bound to a child relation fails fast (no downward reach).
        child_fk = _bind(XrefForeignKeyWidget(model=XrefMtiChild))
        with pytest.raises(ValueError, match="not base.XrefMtiChild"):
            with system_context(reason="test.resources.xref_resolution"):
                child_fk.clean("tests.resource_addon.bare")


@pytest.mark.django_db(transaction=True)
def test_resource_manager_loads_rows_and_resolves_xrefs(
    tmp_path: Path,
) -> None:
    """Resource rows load with label-form FK xrefs on a fresh ledger."""

    class ImportUser(AngeeModel):
        """User-like model loaded from resources."""

        username = models.CharField(max_length=40, unique=True)
        first_name = models.CharField(max_length=40, blank=True)

        class Meta:
            """Django model options for the test model."""

            app_label = "base"
            rebac_resource_type = "base/import-user"

    class ImportNote(AngeeModel):
        """Note-like model referencing a resource-loaded user."""

        title = models.CharField(max_length=80)
        tags = models.JSONField(default=list, blank=True)
        created_by = models.ForeignKey(ImportUser, on_delete=models.CASCADE)

        class Meta:
            """Django model options for the test model."""

            app_label = "base"
            rebac_resource_type = "base/import-note"

    class ResourceLedger(Resource):
        """Concrete resource ledger for the test database."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    owner = _write_resource_files(tmp_path)
    with model_tables((ImportUser, ImportNote, ResourceLedger)):
        result = ResourceLedger.objects.load_addons(
            (owner,),
            tiers=[Resource.Tier.MASTER],
        )

        with system_context(reason="resource load assertions"):
            alice = ImportUser.objects.get(username="alice")
            note = ImportNote.objects.get(title="Framework map")
        with system_context(reason="test.resources.ledger_observation"):
            ledger_xrefs = set(ResourceLedger.objects.values_list("xref", flat=True))

        assert result.created == 2
        assert result.loaded == 2
        assert alice.first_name == "Alice"
        assert note.created_by == alice
        assert note.tags == ["composition", "resources"]
        assert ledger_xrefs == {"user_alice", "note_framework_map"}

        second = ResourceLedger.objects.load_addons(
            (owner,),
            tiers=[Resource.Tier.MASTER],
        )
        assert second.created == 0
        assert second.updated == 0
        assert second.skipped == 2


@pytest.mark.django_db(transaction=True)
def test_a_row_its_file_omits_keeps_its_ledger_row_and_record_and_its_xref_returns_to_that_record(
    tmp_path: Path,
) -> None:
    """A row its file stops listing keeps its ledger row and record; listed again, its xref binds that record.

    A load writes only the rows its files declare: an omitted row's ledger row and
    record stay as they were. The xref stays the record's identity, so a file that
    declares it again updates that same record and makes none.
    """

    class OmittedRow(AngeeModel):
        """Row a resource file declares, then omits, then declares again."""

        name = models.CharField(max_length=40)

        class Meta:
            """Django model options for the test model."""

            app_label = "base"
            rebac_resource_type = "base/omitted-row"

    class OmittedLedger(Resource):
        """Concrete resource ledger for the omitted-row test."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    (tmp_path / "resources").mkdir()
    rows = tmp_path / "resources" / "010_base.omittedrow.csv"
    owner = addon(tmp_path, manifest={"master": ({"path": "010_base.omittedrow.csv"},)})

    def load(body: str) -> LoadResult:
        rows.write_text(body, encoding="utf-8")
        return OmittedLedger.objects.load_addons((owner,), tiers=[Resource.Tier.MASTER])

    def observed() -> tuple[dict[str, dict[str, Any]], dict[Any, str]]:
        with system_context(reason="test.resources.omitted_rows"):
            ledger = {row["xref"]: row for row in OmittedLedger.objects.values()}
            records = dict(OmittedRow.objects.values_list("pk", "name"))
        return ledger, records

    with model_tables((OmittedRow, OmittedLedger)):
        assert load("_xref,name\nkept,Kept\nleft,Left\n").created == 2
        ledger, records = observed()

        omitted = load("_xref,name\nkept,Kept\n")

        assert (omitted.created, omitted.updated, omitted.skipped) == (0, 0, 1)
        # Untouched: the same ledger rows, written at the same time, and the same records.
        assert observed() == (ledger, records)

        returned = load("_xref,name\nkept,Kept\nleft,Left again\n")

        assert (returned.created, returned.updated, returned.skipped) == (0, 1, 1)
        again, now = observed()
        assert {xref: (row["id"], row["target_id"]) for xref, row in again.items()} == {
            xref: (row["id"], row["target_id"]) for xref, row in ledger.items()
        }
        left = next(pk for pk, name in records.items() if name == "Left")
        assert now == {**records, left: "Left again"}


@pytest.mark.django_db(transaction=True)
def test_resource_manager_keeps_same_path_groups_addon_scoped(
    tmp_path: Path,
) -> None:
    """Same-named files in separate addons keep addon-local ledger ownership."""

    class SharedUser(AngeeModel):
        """User-like model loaded from multiple addon resource files."""

        username = models.CharField(max_length=40, unique=True)

        class Meta:
            """Django model options for the test model."""

            app_label = "base"

    class SharedNote(AngeeModel):
        """Note-like model referencing an addon-local resource user."""

        title = models.CharField(max_length=80)
        created_by = models.ForeignKey(SharedUser, on_delete=models.CASCADE)

        class Meta:
            """Django model options for the test model."""

            app_label = "base"

    class SharedLedger(Resource):
        """Concrete resource ledger for addon-scoped grouping tests."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    alpha_root = tmp_path / "alpha"
    beta_root = tmp_path / "beta"
    for root in (alpha_root, beta_root):
        (root / "resources").mkdir(parents=True)
    (alpha_root / "resources" / "010_base.shareduser.csv").write_text(
        "_xref,username\nalpha_user,alpha\n",
        encoding="utf-8",
    )
    (beta_root / "resources" / "010_base.shareduser.csv").write_text(
        "_xref,username\nbeta_user,beta\n",
        encoding="utf-8",
    )
    (beta_root / "resources" / "020_base.sharednote.yaml").write_text(
        "- _xref: beta_note\n  title: Beta note\n  created_by: beta.beta_user\n",
        encoding="utf-8",
    )
    alpha = addon(
        alpha_root,
        name="tests.alpha",
        label="alpha",
        manifest={
            "master": ({"path": '010_base.shareduser.csv'},),
            "install": (),
            "demo": (),
        },
    )
    beta = addon(
        beta_root,
        name="tests.beta",
        label="beta",
        manifest={
            "master": (
                {"path": '010_base.shareduser.csv'},
                {
                    "path": '020_base.sharednote.yaml',
                    "depends_on": '010_base.shareduser.csv',
                },
            ),
            "install": (),
            "demo": (),
        },
    )

    with model_tables((SharedUser, SharedNote, SharedLedger)):
        SharedLedger.objects.load_addons(
            (alpha, beta),
            tiers=[Resource.Tier.MASTER],
        )

        with system_context(reason="resource grouping assertions"):
            beta_user = SharedUser.objects.get(username="beta")
            beta_note = SharedNote.objects.get(title="Beta note")
        with system_context(reason="test.resources.ledger_observation"):
            ledgers = {
                (row.source_addon, row.xref): row.target_model
                for row in SharedLedger.objects.order_by("source_addon", "xref")
            }

        assert beta_note.created_by == beta_user
        assert ledgers[("tests.alpha", "alpha_user")] == "base.SharedUser"
        assert ledgers[("tests.beta", "beta_user")] == "base.SharedUser"
        assert ledgers[("tests.beta", "beta_note")] == "base.SharedNote"


@pytest.mark.django_db(transaction=True)
def test_resource_load_rejects_existing_xref_for_another_model(
    tmp_path: Path,
) -> None:
    """A later load cannot reuse an addon xref for another target model."""

    class CollisionUser(AngeeModel):
        """First target model for ledger collision tests."""

        username = models.CharField(max_length=40, unique=True)

        class Meta:
            """Django model options for the test model."""

            app_label = "base"

    class CollisionNote(AngeeModel):
        """Second target model for ledger collision tests."""

        title = models.CharField(max_length=80)

        class Meta:
            """Django model options for the test model."""

            app_label = "base"

    class CollisionLedger(Resource):
        """Concrete resource ledger for collision tests."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "010_base.collisionuser.csv").write_text(
        "_xref,username\nshared,alice\n",
        encoding="utf-8",
    )
    (resource_dir / "020_base.collisionnote.csv").write_text(
        "_xref,title\nshared,Same xref\n",
        encoding="utf-8",
    )
    owner = addon(
        tmp_path,
        manifest={
            "master": ({"path": '010_base.collisionuser.csv'},),
            "install": ({"path": '020_base.collisionnote.csv'},),
            "demo": (),
        },
    )

    with model_tables((CollisionUser, CollisionNote, CollisionLedger)):
        CollisionLedger.objects.load_addons(
            (owner,),
            tiers=[Resource.Tier.MASTER],
        )

        with pytest.raises(ResourceLoadError, match="xref collision"):
            CollisionLedger.objects.load_addons(
                (owner,),
                tiers=[Resource.Tier.INSTALL],
            )


@pytest.mark.django_db(transaction=True)
def test_resource_load_moves_a_parent_xref_onto_its_child(tmp_path: Path) -> None:
    """An xref recorded on a concrete parent updates its child row and re-targets."""

    class MovedPage(AngeeModel):
        """Parent the xref was first recorded on."""

        title = models.CharField(max_length=40)

        class Meta:
            app_label = "base"

    class MovedNote(MovedPage):
        """Child the declaration now names."""

        body = models.TextField(blank=True)

        class Meta:
            app_label = "base"

    class MovedLedger(Resource):
        """Ledger for the moved-xref test."""

        class Meta(Resource.Meta):
            app_label = "base"
            abstract = False

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "020_base.movednote.csv").write_text(
        "_xref,title,body\nwelcome,Welcome,Seeded\n", encoding="utf-8",
    )
    owner = addon(tmp_path, manifest={
        "master": (),
        "install": ({"path": '020_base.movednote.csv'},),
        "demo": (),
    })

    with model_tables((MovedPage, MovedNote, MovedLedger)):
        with system_context(reason="moved xref fixture"):
            existing = MovedNote.objects.create(title="Welcome", body="Existing")
            parent = MovedPage._default_manager.get(pk=existing.pk)
        with system_context(reason="test.resources.ledger_seed"):
            MovedLedger.objects.create(
                source_addon=owner.name, source_path="resources/010_base.movedpage.csv", xref="welcome",
                target_model=MovedPage._meta.label, target_id=parent.public_id,
                content_hash="sha256:released", tier=Resource.Tier.INSTALL,
            )

        result = MovedLedger.objects.load_addons((owner,), tiers=[Resource.Tier.INSTALL])

        assert (result.created, result.updated) == (0, 1)
        existing.refresh_from_db()
        assert existing.body == "Seeded"
        assert MovedPage._base_manager.count() == 1
        with system_context(reason="test.resources.ledger_observation"):
            ledger = MovedLedger.objects.get(xref="welcome")
        assert (ledger.target_model, ledger.target_id) == (MovedNote._meta.label, existing.public_id)


@pytest.mark.django_db(transaction=True)
def test_resource_validate_cleans_rows_and_resolves_xrefs(
    tmp_path: Path,
) -> None:
    """Validation runs widget cleaning inside a rolled-back import."""

    class ValidateNote(AngeeModel):
        """Note-like model with an FK that must resolve by xref."""

        title = models.CharField(max_length=80)
        created_by = models.ForeignKey(
            "base.ValidateUser",
            on_delete=models.CASCADE,
        )

        class Meta:
            """Django model options for the test model."""

            app_label = "base"

    class ValidateUser(AngeeModel):
        """User-like model referenced by validation rows."""

        username = models.CharField(max_length=40, unique=True)

        class Meta:
            """Django model options for the test model."""

            app_label = "base"

    class ValidateLedger(Resource):
        """Concrete resource ledger for validation tests."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "010_base.validatenote.yaml").write_text(
        "- _xref: note\n  title: Broken reference\n  created_by: tests.resource_addon.missing\n",
        encoding="utf-8",
    )
    owner = addon(
        tmp_path,
        manifest={
            "master": ({"path": '010_base.validatenote.yaml'},),
            "install": (),
            "demo": (),
        },
    )

    with model_tables((ValidateUser, ValidateNote, ValidateLedger)):
        with pytest.raises(ResourceLoadError, match="unresolved xref"):
            ValidateLedger.objects.validate_addons(
                (owner,),
                tiers=[Resource.Tier.MASTER],
            )


@pytest.mark.django_db(transaction=True)
def test_resource_adoption_is_opt_in(tmp_path: Path) -> None:
    """Rows without ledgers adopt existing targets only when requested."""

    class AdoptUser(AngeeModel):
        """Model with a unique natural key suitable for adoption."""

        username = models.CharField(max_length=40, unique=True)

        class Meta:
            """Django model options for the test model."""

            app_label = "base"

    class AdoptLedger(Resource):
        """Concrete resource ledger for adoption tests."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "010_base.adoptuser.csv").write_text(
        "_xref,username\nexisting,alice\n",
        encoding="utf-8",
    )
    manifest: Mapping[str, tuple[Mapping[str, Any], ...]] = {
        "master": (),
        "install": (
            {
                "path": "010_base.adoptuser.csv",
                "adopt": True,
            },
        ),
        "demo": (),
    }
    no_adopt = addon(
        tmp_path,
        manifest={
            **manifest,
            "install": ({"path": '010_base.adoptuser.csv'},),
        },
    )

    with model_tables((AdoptUser, AdoptLedger)):
        with system_context(reason="resource adoption fixture"):
            AdoptUser.objects.create(username="alice")
        with pytest.raises(MissingActorError):
            AdoptUser.objects.count()
        with pytest.raises((IntegrityError, ResourceLoadError)):
            AdoptLedger.objects.load_addons(
                (no_adopt,),
                tiers=[Resource.Tier.INSTALL],
            )

        owner = addon(tmp_path, manifest=manifest)
        result = AdoptLedger.objects.load_addons(
            (owner,),
            tiers=[Resource.Tier.INSTALL],
        )

        assert result.created == 0
        assert result.updated == 1
        assert result.skipped == 0
        with system_context(reason="resource adoption assertions"):
            assert AdoptUser.objects.count() == 1
        with system_context(reason="test.resources.ledger_observation"):
            assert AdoptLedger.objects.get(xref="existing").target_id
        with pytest.raises(MissingActorError):
            AdoptUser.objects.count()


@pytest.mark.django_db(transaction=True)
def test_resource_adoption_uses_explicit_unique_field(
    tmp_path: Path,
) -> None:
    """A named adoption field resolves ambiguity between unique fields."""

    class ExplicitAdoptUser(AngeeModel):
        """Model with multiple unique fields."""

        username = models.CharField(max_length=40, unique=True)
        email = models.EmailField(unique=True)

        class Meta:
            """Django model options for the test model."""

            app_label = "base"

    class ExplicitAdoptLedger(Resource):
        """Concrete resource ledger for explicit adoption tests."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "010_base.explicitadoptuser.csv").write_text(
        "_xref,username,email\nexisting,alice,alice@example.test\n",
        encoding="utf-8",
    )
    owner = addon(
        tmp_path,
        manifest={
            "master": (),
            "install": (
                {
                    "path": '010_base.explicitadoptuser.csv',
                    "adopt": "username",
                },
            ),
            "demo": (),
        },
    )

    with model_tables((ExplicitAdoptUser, ExplicitAdoptLedger)):
        with system_context(reason="explicit adoption fixture"):
            ExplicitAdoptUser.objects.create(
                username="alice",
                email="alice@example.test",
            )

        result = ExplicitAdoptLedger.objects.load_addons(
            (owner,),
            tiers=[Resource.Tier.INSTALL],
        )

        assert result.updated == 1
        assert result.skipped == 0
        with system_context(reason="explicit adoption assertions"):
            assert ExplicitAdoptUser.objects.count() == 1
        with system_context(reason="test.resources.ledger_observation"):
            assert ExplicitAdoptLedger.objects.get(xref="existing").target_id


@pytest.mark.django_db(transaction=True)
def test_resource_adoption_repairs_stale_ledger_target(tmp_path: Path) -> None:
    """A stale ledger target is repaired through the declared adoption key."""

    class StaleLedgerUser(AngeeModel):
        """Model with a unique natural key and a mutable seeded value."""

        username = models.CharField(max_length=40, unique=True)
        label = models.CharField(max_length=80, blank=True)

        class Meta:
            """Django model options for the stale-ledger adoption test model."""

            app_label = "base"

    class StaleLedger(Resource):
        """Concrete resource ledger for stale-ledger adoption tests."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "010_base.staleledgeruser.csv").write_text(
        "_xref,username,label\nadmin,admin,Seeded\n",
        encoding="utf-8",
    )
    owner = addon(
        tmp_path,
        manifest={
            "master": (),
            "install": (
                {
                    "path": '010_base.staleledgeruser.csv',
                    "adopt": "username",
                },
            ),
            "demo": (),
        },
    )

    with model_tables((StaleLedgerUser, StaleLedger)):
        with system_context(reason="stale-ledger adoption fixture"):
            existing = StaleLedgerUser.objects.create(username="admin", label="Existing")
        with system_context(reason="test.resources.ledger_seed"):
            StaleLedger.objects.create(
                source_addon=owner.name,
                source_path="resources/010_base.staleledgeruser.csv",
                tier=Resource.Tier.INSTALL,
                xref="admin",
                content_hash="sha256:stale",
                target_model=StaleLedgerUser._meta.label,
                target_id="usr_stale",
            )

        result = StaleLedger.objects.load_addons(
            (owner,),
            tiers=[Resource.Tier.INSTALL],
        )

        assert result.created == 0
        assert result.updated == 1
        assert result.skipped == 0
        existing.refresh_from_db()
        assert existing.label == "Seeded"
        with system_context(reason="stale-ledger adoption assertions"):
            assert StaleLedgerUser.objects.count() == 1
        with system_context(reason="test.resources.ledger_observation"):
            assert StaleLedger.objects.get(xref="admin").target_id == existing.public_id

        second = StaleLedger.objects.load_addons(
            (owner,),
            tiers=[Resource.Tier.INSTALL],
        )
        assert second.created == 0
        assert second.updated == 0
        assert second.skipped == 1


@pytest.mark.django_db(transaction=True)
def test_stale_ledger_pointer_to_wrong_live_row_is_repaired(tmp_path: Path) -> None:
    """A ledger sqid that resolves to the WRONG live row is treated as stale.

    Sqids encode pks, so after a table drop+recreate (a dev re-migration) a
    surviving ledger pointer resolves to whatever new row reused the pk. The
    loader must not skip the seed as "unchanged" (the content hash still
    matches) nor write over the interloper: the adopt identity disagrees, so
    the seed is re-created and the ledger repointed.
    """

    class StalePointerUser(AngeeModel):
        """Model with a unique natural key for wrong-live-row repair tests."""

        username = models.CharField(max_length=40, unique=True)
        label = models.CharField(max_length=80, blank=True)

        class Meta:
            """Django model options for the stale-pointer test model."""

            app_label = "base"

    class StalePointerLedger(Resource):
        """Concrete resource ledger for stale-pointer repair tests."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "010_base.stalepointeruser.csv").write_text(
        "_xref,username,label\nadmin,admin,Seeded\n",
        encoding="utf-8",
    )
    owner = addon(
        tmp_path,
        manifest={
            "master": (),
            "install": (
                {
                    "path": '010_base.stalepointeruser.csv',
                    "adopt": "username",
                },
            ),
            "demo": (),
        },
    )

    with model_tables((StalePointerUser, StalePointerLedger)):
        first = StalePointerLedger.objects.load_addons(
            (owner,),
            tiers=[Resource.Tier.INSTALL],
        )
        assert first.created == 1
        with system_context(reason="stale-pointer fixture"):
            seeded_pk = StalePointerUser.objects.get(username="admin").pk
            # The drop+recreate: the seeded row vanishes and an unrelated row
            # reuses its pk, so the untouched ledger sqid now resolves to it.
            StalePointerUser.objects.all().delete()
            interloper = StalePointerUser.objects.create(pk=seeded_pk, username="interloper", label="Existing")

        result = StalePointerLedger.objects.load_addons(
            (owner,),
            tiers=[Resource.Tier.INSTALL],
        )

        assert result.skipped == 0
        assert result.created == 1
        interloper.refresh_from_db()
        assert (interloper.username, interloper.label) == ("interloper", "Existing")
        with system_context(reason="stale-pointer assertions"):
            seeded = StalePointerUser.objects.get(username="admin")
            assert seeded.label == "Seeded"
        with system_context(reason="test.resources.ledger_observation"):
            assert StalePointerLedger.objects.get(xref="admin").target_id == seeded.public_id

        steady = StalePointerLedger.objects.load_addons(
            (owner,),
            tiers=[Resource.Tier.INSTALL],
        )
        assert steady.created == 0
        assert steady.updated == 0
        assert steady.skipped == 1


@pytest.mark.django_db(transaction=True)
def test_resource_adoption_accepts_composite_unique_fields(tmp_path: Path) -> None:
    """Resource adoption can match existing rows by a composite unique key."""

    class CompositeClient(AngeeModel):
        """Model whose public identity is a composite natural key."""

        slug = models.SlugField()
        environment = models.CharField(max_length=32, default="prod")
        label = models.CharField(max_length=80, blank=True)

        class Meta:
            """Django model options for the test model."""

            app_label = "base"
            constraints = (
                models.UniqueConstraint(
                    fields=("slug", "environment"),
                    name="uniq_resource_composite_client",
                ),
            )

    class CompositeLedger(Resource):
        """Concrete resource ledger for composite adoption tests."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "010_base.compositeclient.csv").write_text(
        "_xref,slug,environment,label\nanthropic,anthropic,prod,Seeded\n",
        encoding="utf-8",
    )
    owner = addon(
        tmp_path,
        manifest={
            "master": (),
            "install": (
                {
                    "path": '010_base.compositeclient.csv',
                    "adopt": ["slug", "environment"],
                },
            ),
            "demo": (),
        },
    )

    with model_tables((CompositeClient, CompositeLedger)):
        with system_context(reason="composite adoption fixture"):
            existing = CompositeClient.objects.create(slug="anthropic", environment="prod", label="Existing")

        result = CompositeLedger.objects.load_addons(
            (owner,),
            tiers=[Resource.Tier.INSTALL],
        )

        assert result.created == 0
        assert result.updated == 1
        assert result.skipped == 0
        existing.refresh_from_db()
        assert existing.label == "Seeded"
        with system_context(reason="test.resources.ledger_observation"):
            assert CompositeLedger.objects.get(xref="anthropic").target_id == existing.public_id

        second = CompositeLedger.objects.load_addons(
            (owner,),
            tiers=[Resource.Tier.INSTALL],
        )
        assert second.created == 0
        assert second.updated == 0
        assert second.skipped == 1

        (resource_dir / "010_base.compositeclient.csv").write_text(
            "_xref,slug,environment,label\nanthropic,anthropic,prod,Changed\n",
            encoding="utf-8",
        )
        third = CompositeLedger.objects.load_addons(
            (owner,),
            tiers=[Resource.Tier.INSTALL],
        )
        assert third.created == 0
        assert third.updated == 1
        assert third.skipped == 0
        existing.refresh_from_db()
        assert existing.label == "Changed"


@pytest.mark.django_db(transaction=True)
def test_resource_adoption_accepts_mti_parent_unique_fields(tmp_path: Path) -> None:
    """A child can adopt through a natural key constrained on its concrete parent."""

    class ParentDocument(AngeeModel):
        """Parent owns the natural key."""

        vault = models.CharField(max_length=40)
        title = models.CharField(max_length=40)

        class Meta:
            app_label = "base"
            constraints = (models.UniqueConstraint(fields=("vault", "title"), name="uniq_resource_parent_document"),)

    class ChildDocument(ParentDocument):
        """Child inherits the natural key without restating its constraint."""

        body = models.TextField(blank=True)

        class Meta:
            app_label = "base"

    class DocumentLedger(Resource):
        """Ledger for the inherited-key test."""

        class Meta(Resource.Meta):
            app_label = "base"
            abstract = False

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "010_base.childdocument.csv").write_text(
        "_xref,vault,title,body\ndocument,home,Welcome,Seeded\n", encoding="utf-8",
    )
    owner = addon(tmp_path, manifest={
        "master": (),
        "install": ({"path": '010_base.childdocument.csv', "adopt": ["vault", "title"]},),
        "demo": (),
    })

    with model_tables((ParentDocument, ChildDocument, DocumentLedger)):
        with system_context(reason="mti adoption fixture"):
            existing = ChildDocument.objects.create(vault="home", title="Welcome", body="Existing")

        result = DocumentLedger.objects.load_addons((owner,), tiers=[Resource.Tier.INSTALL])

        assert (result.created, result.updated) == (0, 1)
        existing.refresh_from_db()
        assert existing.body == "Seeded"
        with system_context(reason="test.resources.ledger_observation"):
            assert DocumentLedger.objects.get(xref="document").target_id == existing.public_id


@pytest.mark.django_db(transaction=True)
def test_resource_adoption_accepts_a_single_conditional_unique_field(tmp_path: Path) -> None:
    """String adoption selects only the row inside a conditional key's scope."""

    class ConditionalKeyRow(AngeeModel):
        """Lineage-shaped row whose stable key is unique only on its head."""

        key = models.SlugField(blank=True, default="")
        label = models.CharField(max_length=80, blank=True)
        lineage_head = models.ForeignKey(
            "self",
            blank=True,
            null=True,
            on_delete=models.CASCADE,
            related_name="versions",
        )

        class Meta:
            """Django model options for conditional string adoption."""

            app_label = "base"
            constraints = (
                models.UniqueConstraint(
                    fields=("key",),
                    condition=models.Q(lineage_head__isnull=True) & ~models.Q(key=""),
                    name="uniq_resource_conditional_key_head",
                ),
            )

    class ConditionalKeyLedger(Resource):
        """Concrete resource ledger for conditional string adoption."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "010_base.conditionalkeyrow.csv").write_text(
        "_xref,key,label\nseeded,stable-key,Seeded\n",
        encoding="utf-8",
    )
    owner = addon(
        tmp_path,
        manifest={
            "master": (),
            "install": (
                {
                    "path": '010_base.conditionalkeyrow.csv',
                    "adopt": "key",
                },
            ),
            "demo": (),
        },
    )

    with model_tables((ConditionalKeyRow, ConditionalKeyLedger)):
        with system_context(reason="conditional-key adoption fixture"):
            head = ConditionalKeyRow.objects.create(key="stable-key", label="Existing head")
            version = ConditionalKeyRow.objects.create(
                key="stable-key",
                label="Published version",
                lineage_head=head,
            )

        result = ConditionalKeyLedger.objects.load_addons(
            (owner,),
            tiers=[Resource.Tier.INSTALL],
        )

        assert result.created == 0
        assert result.updated == 1
        head.refresh_from_db()
        version.refresh_from_db()
        assert head.label == "Seeded"
        assert version.label == "Published version"
        with system_context(reason="test.resources.ledger_observation"):
            assert ConditionalKeyLedger.objects.get(xref="seeded").target_id == head.public_id


@pytest.mark.django_db(transaction=True)
def test_resource_adoption_rejects_ambiguous_conditional_key_matches(tmp_path: Path) -> None:
    """A corrupted conditional-key scope fails fast instead of declining adoption."""

    class AmbiguousConditionalKeyRow(AngeeModel):
        """Row whose database constraint is removed to simulate corrupt legacy data."""

        key = models.SlugField(blank=True, default="")
        is_head = models.BooleanField(default=True)

        class Meta:
            """Django model options for ambiguous conditional-key adoption."""

            app_label = "base"
            constraints = (
                models.UniqueConstraint(
                    fields=("key",),
                    condition=models.Q(is_head=True) & ~models.Q(key=""),
                    name="uniq_resource_ambiguous_conditional_key",
                ),
            )

    class AmbiguousConditionalKeyLedger(Resource):
        """Concrete resource ledger for ambiguous conditional-key adoption."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "010_base.ambiguousconditionalkeyrow.csv").write_text(
        "_xref,key,is_head\nseeded,stable-key,true\n",
        encoding="utf-8",
    )
    owner = addon(
        tmp_path,
        manifest={
            "master": (),
            "install": (
                {
                    "path": '010_base.ambiguousconditionalkeyrow.csv',
                    "adopt": "key",
                },
            ),
            "demo": (),
        },
    )

    constraint = AmbiguousConditionalKeyRow._meta.constraints[0]
    with model_tables((AmbiguousConditionalKeyRow, AmbiguousConditionalKeyLedger)):
        with connection.schema_editor() as schema_editor:
            schema_editor.remove_constraint(AmbiguousConditionalKeyRow, constraint)
        with system_context(reason="ambiguous conditional-key adoption fixture"):
            AmbiguousConditionalKeyRow.objects.bulk_create(
                (
                    AmbiguousConditionalKeyRow(key="stable-key", is_head=True),
                    AmbiguousConditionalKeyRow(key="stable-key", is_head=True),
                )
            )

        with pytest.raises(ResourceLoadError, match="adopt field 'key' matched multiple rows"):
            AmbiguousConditionalKeyLedger.objects.load_addons(
                (owner,),
                tiers=[Resource.Tier.INSTALL],
            )


@pytest.mark.django_db(transaction=True)
def test_resource_adoption_rejects_an_uncovered_string_field(tmp_path: Path) -> None:
    """String adoption still rejects fields without either supported uniqueness form."""

    class UncoveredAdoptRow(AngeeModel):
        """Row whose key has no uniqueness guarantee."""

        key = models.SlugField()

        class Meta:
            """Django model options for uncovered adoption fields."""

            app_label = "base"

    class UncoveredAdoptLedger(Resource):
        """Concrete resource ledger for uncovered adoption fields."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "010_base.uncoveredadoptrow.csv").write_text(
        "_xref,key\nseeded,stable-key\n",
        encoding="utf-8",
    )
    owner = addon(
        tmp_path,
        manifest={
            "master": (),
            "install": (
                {
                    "path": '010_base.uncoveredadoptrow.csv',
                    "adopt": "key",
                },
            ),
            "demo": (),
        },
    )

    with model_tables((UncoveredAdoptRow, UncoveredAdoptLedger)):
        with pytest.raises(ResourceLoadError, match="adopt field 'key' must be a unique model field"):
            UncoveredAdoptLedger.objects.load_addons(
                (owner,),
                tiers=[Resource.Tier.INSTALL],
            )


@pytest.mark.django_db(transaction=True)
def test_resource_adoption_accepts_conditional_composite_unique_fields(tmp_path: Path) -> None:
    """Resource adoption can reuse rows governed by a conditional composite unique key."""

    class ConditionalOwner(AngeeModel):
        """Model addressed by xref from the conditional adoption key."""

        username = models.CharField(max_length=40, unique=True)

        class Meta:
            """Django model options for the conditional owner test model."""

            app_label = "base"

    class ConditionalCredential(AngeeModel):
        """Model whose local identity is unique only for provider-less rows."""

        user = models.ForeignKey(ConditionalOwner, on_delete=models.CASCADE)
        name = models.CharField(max_length=40, blank=True)
        oauth_client = models.CharField(max_length=40, blank=True, null=True)
        label = models.CharField(max_length=80, blank=True)

        class Meta:
            """Django model options for the conditional adoption test model."""

            app_label = "base"
            constraints = (
                models.UniqueConstraint(
                    fields=("user", "name"),
                    condition=models.Q(oauth_client__isnull=True) & ~models.Q(name=""),
                    name="uniq_resource_conditional_credential",
                ),
            )

    class ConditionalLedger(Resource):
        """Concrete resource ledger for conditional adoption tests."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "010_base.conditionalowner.csv").write_text(
        "_xref,username\nadmin,admin\n",
        encoding="utf-8",
    )
    (resource_dir / "010_base.conditionalcredential.csv").write_text(
        "_xref,user,name,label\nstatic-key,resource_addon.admin,api-key,Seeded\n",
        encoding="utf-8",
    )
    (resource_dir / "020_base.conditionalcredential.csv").write_text(
        "_xref,user,name,oauth_client,label\nstatic-key-oauth,resource_addon.admin,api-key,client-a,OAuth row\n",
        encoding="utf-8",
    )
    owner = addon(
        tmp_path,
        manifest={
            "master": (),
            "install": (
                {
                    "path": '010_base.conditionalowner.csv',
                    "adopt": "username",
                },
                {
                    "path": '010_base.conditionalcredential.csv',
                    "depends_on": '010_base.conditionalowner.csv',
                    "adopt": ["user", "name"],
                },
                {
                    "path": '020_base.conditionalcredential.csv',
                    "depends_on": '010_base.conditionalcredential.csv',
                    "adopt": ["user", "name"],
                },
            ),
            "demo": (),
        },
    )

    with model_tables((ConditionalOwner, ConditionalCredential, ConditionalLedger)):
        with system_context(reason="conditional adoption fixture"):
            user = ConditionalOwner.objects.create(username="admin")
            existing = ConditionalCredential.objects.create(user=user, name="api-key", label="Existing")

        result = ConditionalLedger.objects.load_addons(
            (owner,),
            tiers=[Resource.Tier.INSTALL],
        )

        assert result.created == 1
        assert result.updated == 2
        assert result.skipped == 0
        existing.refresh_from_db()
        assert existing.label == "Seeded"
        with system_context(reason="conditional adoption assertions"):
            assert ConditionalCredential.objects.count() == 2
            oauth_row = ConditionalCredential.objects.get(oauth_client="client-a")
        assert oauth_row.name == "api-key"
        assert oauth_row.label == "OAuth row"
        with system_context(reason="test.resources.ledger_observation"):
            assert ConditionalLedger.objects.get(xref="static-key").target_id == existing.public_id
            assert ConditionalLedger.objects.get(xref="static-key-oauth").target_id == oauth_row.public_id

        second = ConditionalLedger.objects.load_addons(
            (owner,),
            tiers=[Resource.Tier.INSTALL],
        )
        assert second.created == 0
        assert second.updated == 0
        assert second.skipped == 3


@pytest.mark.django_db(transaction=True)
def test_resource_adoption_rejects_ambiguous_unique_fields(
    tmp_path: Path,
) -> None:
    """Implicit adoption fails when a row has multiple unique candidates."""

    class AmbiguousAdoptUser(AngeeModel):
        """Model with multiple unique fields."""

        username = models.CharField(max_length=40, unique=True)
        email = models.EmailField(unique=True)

        class Meta:
            """Django model options for the test model."""

            app_label = "base"

    class AmbiguousAdoptLedger(Resource):
        """Concrete resource ledger for ambiguous adoption tests."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "010_base.ambiguousadoptuser.csv").write_text(
        "_xref,username,email\nexisting,alice,alice@example.test\n",
        encoding="utf-8",
    )
    owner = addon(
        tmp_path,
        manifest={
            "master": (),
            "install": (
                {
                    "path": '010_base.ambiguousadoptuser.csv',
                    "adopt": True,
                },
            ),
            "demo": (),
        },
    )

    with model_tables((AmbiguousAdoptUser, AmbiguousAdoptLedger)):
        with system_context(reason="ambiguous adoption fixture"):
            AmbiguousAdoptUser.objects.create(
                username="alice",
                email="alice@example.test",
            )

        with pytest.raises(ResourceLoadError, match="multiple unique"):
            AmbiguousAdoptLedger.objects.load_addons(
                (owner,),
                tiers=[Resource.Tier.INSTALL],
            )


def test_resource_entry_normalizes_and_validates_grant_kind(tmp_path: Path) -> None:
    """A ``kind = "grants"`` entry normalizes; an unknown kind fails fast."""

    grant_entry = ResourceEntry.from_declaration(
        addon(tmp_path),
        "demo",
        {"path": "grants/010_demo.yaml", "kind": "grants"},
    )
    assert grant_entry.kind == "grants"

    default_entry = ResourceEntry.from_declaration(addon(tmp_path), "demo", {"path": "resources/010_base.thing.yaml"})
    assert default_entry.kind == "rows"

    with pytest.raises(ImproperlyConfigured, match="Unknown resource entry kind"):
        ResourceEntry.from_declaration(addon(tmp_path), "demo", {"path": "grants/010_demo.yaml", "kind": "roles"})


def test_grant_rows_reject_malformed_records(tmp_path: Path) -> None:
    """Grant rows require exactly resource/relation/subject and no model."""

    grants_dir = tmp_path / "grants"
    grants_dir.mkdir()
    manifest = {"master": (), "install": (), "demo": ({"path": "grants/010_demo.yaml", "kind": "grants"},)}

    (grants_dir / "010_demo.yaml").write_text(
        '- resource: "angee/role:admin"\n  relation: "member"\n',
        encoding="utf-8",
    )
    missing = ResourceEntry.from_declaration(addon(tmp_path, manifest=manifest), "demo", manifest["demo"][0])
    with pytest.raises(ResourceLoadError, match="missing subject"):
        missing.read_grant_rows()

    (grants_dir / "010_demo.yaml").write_text(
        '- resource: "angee/role:admin"\n  relation: "member"\n  subject: "iam.alice"\n  caveat: "x"\n',
        encoding="utf-8",
    )
    unknown = ResourceEntry.from_declaration(addon(tmp_path, manifest=manifest), "demo", manifest["demo"][0])
    with pytest.raises(ResourceLoadError, match="unknown field.*caveat"):
        unknown.read_grant_rows()

    (grants_dir / "010_demo.yaml").write_text(
        "_meta:\n  model: base.Thing\nrows:\n"
        '  - resource: "angee/role:admin"\n    relation: "member"\n    subject: "iam.alice"\n',
        encoding="utf-8",
    )
    with_model = ResourceEntry.from_declaration(addon(tmp_path, manifest=manifest), "demo", manifest["demo"][0])
    with pytest.raises(ResourceLoadError, match="grants entry declares no model"):
        with_model.read_grant_rows()


@pytest.mark.django_db(transaction=True)
def test_grant_tuple_resolves_xref_const_role_and_wildcard(tmp_path: Path) -> None:
    """A grant row resolves a row xref, a const-id literal, a role subject-set, and the wildcard."""

    from rebac import ObjectRef, SubjectRef, anonymous_actor, to_object_ref

    class GrantDoc(AngeeModel):
        """Row addressed by xref from the resource side of a grant."""

        title = models.CharField(max_length=40)

        class Meta:
            """Django model options for the grant-resource test model."""

            app_label = "base"
            rebac_resource_type = "base/grant-doc"

    class GrantResolverLedger(Resource):
        """Concrete resource ledger for grant-resolution tests."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    with model_tables((GrantDoc, GrantResolverLedger)):
        aliases = {"tests.resource_addon": "tests.resource_addon", "resource_addon": "tests.resource_addon"}
        with system_context(reason="grant resolver setup"):
            doc = GrantDoc.objects.create(title="Doc")
        with system_context(reason="test.resources.ledger_seed"):
            GrantResolverLedger.objects.create(
                source_addon="tests.resource_addon",
                source_path="grants/010_demo.yaml",
                tier=Resource.Tier.DEMO,
                xref="doc",
                content_hash="sha256:x",
                target_model=GrantDoc._meta.label,
                target_id=doc.public_id,
            )
        entry = ResourceEntry.from_declaration(
            addon(tmp_path), "demo", {"path": "grants/010_demo.yaml", "kind": "grants"}
        )

        def _row(resource: str, relation: str, subject: str) -> GrantRow:
            return GrantRow(entry=entry, resource=resource, relation=relation, subject=subject, index=1)

        # Grants resolve under the loader's elevated context; mirror it here. A
        # plain (non-MTI) resource and a literal ref each name exactly one tuple.
        with system_context(reason="grant resolver assertions"):
            (row_xref,) = _grant_tuples(_row("resource_addon.doc", "direct_member", "*"), GrantResolverLedger, aliases)
            assert row_xref.resource == to_object_ref(doc)
            assert row_xref.relation == "direct_member"
            assert row_xref.subject == anonymous_actor()

            (literal,) = _grant_tuples(
                _row("angee/role:admin", "member", "products/role:mgr#member"), GrantResolverLedger, aliases
            )
            assert literal.resource == ObjectRef("angee/role", "admin")
            assert literal.subject == SubjectRef(ObjectRef("products/role", "mgr"), "member")


@pytest.mark.django_db(transaction=True)
def test_grant_fixtures_load_and_are_idempotent(tmp_path: Path, monkeypatch: Any) -> None:
    """A grants-tier fixture materializes REBAC tuples idempotently through the loader.

    An unchanged re-load is a *true* no-op: only missing tuples are written, so the
    second load calls ``write_relationships`` with nothing to write — no audit entry
    or zookie bump for grants that already exist.
    """

    from django.contrib.auth import get_user_model
    from rebac import to_subject_ref
    from rebac.models import active_relationship_model

    from angee.resources import grants as grants_module

    written: list[int] = []
    real_write = grants_module.write_relationships

    def _spy_write(tuples: Any) -> Any:
        rows = list(tuples)
        written.append(len(rows))
        return real_write(rows)

    monkeypatch.setattr(grants_module, "write_relationships", _spy_write)

    class GrantLoadLedger(Resource):
        """Concrete resource ledger for grant-load tests."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    user_model = get_user_model()
    with model_tables((GrantLoadLedger,)):
        # Grants are validated on write against the session's composed REBAC schema.
        with system_context(reason="grant load setup"):
            alice = user_model.objects.create(username="grant-alice")
        with system_context(reason="test.resources.ledger_seed"):
            GrantLoadLedger.objects.create(
                source_addon="tests.resource_addon",
                source_path="grants/010_demo.yaml",
                tier=Resource.Tier.DEMO,
                xref="alice",
                content_hash="sha256:x",
                target_model=user_model._meta.label,
                target_id=alice.public_id,
            )
        grants_dir = tmp_path / "resources" / "grants"
        grants_dir.mkdir(parents=True)
        (grants_dir / "010_demo.yaml").write_text(
            '- resource: "storage/role:storage_admin"\n'
            '  relation: "member"\n'
            '  subject: "resource_addon.alice"\n'
            '- resource: "storage/drive:demo-drive"\n'
            '  relation: "editor"\n'
            '  subject: "auth/user:*"\n',
            encoding="utf-8",
        )
        owner = addon(
            tmp_path,
            manifest={
                "master": (),
                "install": (),
                "demo": ({"path": "grants/010_demo.yaml", "kind": "grants"},),
            },
        )

        result = GrantLoadLedger.objects.load_addons((owner,), tiers=[Resource.Tier.DEMO], allow_non_dev=True)

        assert result.created == 2
        assert result.skipped == 0
        # The first load writes exactly the two missing tuples.
        assert written == [2]
        relationship_model = active_relationship_model()
        alice_subject = to_subject_ref(alice)
        with system_context(reason="grant load assertions"):
            assert relationship_model._default_manager.filter(
                resource_type="storage/role",
                resource_id="storage_admin",
                relation="member",
                subject_type=alice_subject.subject_type,
                subject_id=alice_subject.subject_id,
            ).exists()
            assert relationship_model._default_manager.filter(
                resource_type="storage/drive",
                resource_id="demo-drive",
                relation="editor",
                subject_type="auth/user",
                subject_id="*",
            ).exists()

        second = GrantLoadLedger.objects.load_addons((owner,), tiers=[Resource.Tier.DEMO], allow_non_dev=True)
        assert second.created == 0
        assert second.skipped == 2
        # The unchanged re-load wrote nothing new — a true no-op, no churn.
        assert written == [2]


@pytest.mark.django_db(transaction=True)
def test_row_dependency_on_grant_is_applied_before_validation(tmp_path: Path) -> None:
    """Dependent rows and hooks see grants; failed imports and dry runs roll them back."""

    from rebac.models import active_relationship_model

    def grant_exists() -> bool:
        return active_relationship_model()._default_manager.filter(
            resource_type="storage/drive", resource_id="ordered-drive", relation="editor",
            subject_type="auth/user", subject_id="*",
        ).exists()

    hooks = []

    class GrantDependentRow(ResourceLoadMixin, AngeeModel):
        """A row whose domain validation requires a preceding membership grant."""

        title = models.CharField(max_length=80)

        class Meta:
            app_label = "base"

        def clean(self) -> None:
            super().clean()
            if not grant_exists():
                raise ValidationError("Required grant has not loaded.")
            if self.title == "invalid":
                raise ValidationError("Invalid dependent row.")

        @classmethod
        def after_resource_load(cls, instances, **kwargs) -> None:
            hooks.append(grant_exists())

    class OrderedGrantLedger(Resource):
        """Concrete ledger for dependency ordering and rollback checks."""

        class Meta(Resource.Meta):
            app_label = "base"
            abstract = False

    (tmp_path / "resources").mkdir()
    (tmp_path / "resources" / "grants.yaml").write_text(
        '- resource: "storage/drive:ordered-drive"\n'
        '  relation: "editor"\n  subject: "auth/user:*"\n', encoding="utf-8",
    )
    rows_path = tmp_path / "resources" / "010_base.grantdependentrow.csv"
    rows_path.write_text("_xref,title\ndependent,invalid\n", encoding="utf-8")
    owner = addon(tmp_path, manifest={"master": (), "install": (), "demo": (
        {"path": rows_path.name, "depends_on": "grants.yaml"},
        {"path": "grants.yaml", "kind": "grants"},
    )})
    with model_tables((GrantDependentRow, OrderedGrantLedger)):
        def load(*, dry_run=False):
            return OrderedGrantLedger.objects.load_addons(
                (owner,), tiers=[Resource.Tier.DEMO], allow_non_dev=True, dry_run=dry_run,
            )

        with pytest.raises(ResourceLoadError, match="Invalid dependent row"):
            load()
        with system_context(reason="resource ordering assertions"):
            assert not grant_exists()
            assert not GrantDependentRow.objects.exists()

        rows_path.write_text("_xref,title\ndependent,valid\n", encoding="utf-8")
        load(dry_run=True)
        with system_context(reason="resource ordering assertions"):
            assert not grant_exists()
            assert not OrderedGrantLedger.objects.exists()
        assert hooks == []

        first = load()
        assert first.created == 2
        assert hooks == [True]
        second = load()
        assert second.created == 0
        assert second.skipped == 2
        assert hooks == [True, True]


@pytest.mark.django_db(transaction=True)
def test_a_post_load_hook_refuses_the_load_and_the_load_names_its_file(tmp_path: Path) -> None:
    """A hook refuses by raising ``ValidationError``: the load reports ``ResourceLoadError`` led by the file, as for a
    refused row, a keyed error's field names kept, the hook's error as its cause, and nothing it wrote stays."""

    class RefusedRow(ResourceLoadMixin, AngeeModel):
        """A row whose post-load hook refuses every load."""

        title = models.CharField(max_length=80)

        class Meta:
            app_label = "base"

        @classmethod
        def after_resource_load(cls, instances, **kwargs) -> None:
            raise refusal

    class RefusedLedger(Resource):
        """Concrete ledger for the refused load."""

        class Meta(Resource.Meta):
            app_label = "base"
            abstract = False

    (tmp_path / "resources").mkdir()
    rows_path = tmp_path / "resources" / "010_base.refusedrow.csv"
    rows_path.write_text("_xref,title\nfirst,First\n", encoding="utf-8")
    owner = addon(tmp_path, manifest={"master": (), "install": (), "demo": ({"path": rows_path.name},)})
    with model_tables((RefusedRow, RefusedLedger)):
        for refusal, words in (
            (ValidationError(["The rows do not hold together.", "Nor apart."]),
             "The rows do not hold together.; Nor apart."),
            (ValidationError({"title": ["Name the row."], "__all__": ["The set is incomplete."]}),
             "title: Name the row.; The set is incomplete."),
        ):
            with pytest.raises(ResourceLoadError) as refused:
                RefusedLedger.objects.load_addons((owner,), tiers=[Resource.Tier.DEMO], allow_non_dev=True)
            assert str(refused.value) == f"{owner.name}:resources/{rows_path.name}: {words}"
            assert refused.value.__cause__ is refusal
            with system_context(reason="resource hook refusal assertions"):
                assert not RefusedRow.objects.exists()
                assert not RefusedLedger.objects.exists()


def test_unchanged_grant_batches_use_one_native_key_read(db: None, tmp_path: Path) -> None:
    """Reloading many grants skips every tuple without per-row reads or writes."""

    from django.contrib.auth import get_user_model
    from rebac import ObjectRef, RelationshipTuple, to_subject_ref, write_relationships
    from rebac.models import PermissionAuditEvent

    from angee.base.identity import public_subject_ref

    user = get_user_model().objects.create_user(username="grant-batch-reader")
    subject = to_subject_ref(user)
    entry = ResourceEntry.from_declaration(addon(tmp_path), "install", {"path": "grants.yaml", "kind": "grants"})
    rows = tuple(GrantRow(
        entry=entry, resource=f"angee/role:batch-{index}",
        relation="member", subject=str(public_subject_ref(subject)), index=index,
    ) for index in range(24))
    groups = (GrantGroup(entry=entry, rows=(*rows, rows[0])),)
    with system_context(reason="test.resources.grant_batch"):
        write_relationships([RelationshipTuple(
            resource=ObjectRef("angee/role", f"batch-{index}"),
            relation="member", subject=subject,
        ) for index in range(8)])
        assert materialize_grant_groups(groups, ledger_model=ResourceLedger, addon_aliases={}) == (16, 8)
        audit_count = PermissionAuditEvent.objects.count()
        with CaptureQueriesContext(connection) as captured:
            assert materialize_grant_groups(groups, ledger_model=ResourceLedger, addon_aliases={}) == (0, 24)
        assert len(captured) == 1
        assert PermissionAuditEvent.objects.count() == audit_count


@pytest.mark.django_db(transaction=True)
def test_grant_on_mti_child_lands_on_every_identity(tmp_path: Path) -> None:
    """A grant on an MTI child row lands on every REBAC identity it IS-A.

    ``MtiChild`` IS-A ``MtiParent`` (shared primary key), so a ``reader`` grant on
    the child materializes a tuple on both the child type and each REBAC-registered
    parent type — and a ``read`` passes whether the row is reached as the child or
    through a foreign key typed to the parent (the edge the parent-typed FK scopes).
    A plain (non-MTI) grant still writes exactly one tuple.
    """

    from django.contrib.auth import get_user_model
    from rebac import ObjectRef, to_object_ref, to_subject_ref
    from rebac.backends import backend
    from rebac.models import active_relationship_model
    from rebac.resources import model_resource_type
    from tests.mtidemo.models import MtiChild, MtiParent

    class MtiGrantLedger(Resource):
        """Concrete resource ledger for the MTI grant test."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    aliases = {"tests.resource_addon": "tests.resource_addon", "resource_addon": "tests.resource_addon"}
    user_model = get_user_model()
    with model_tables((MtiGrantLedger,)):
        # Grants are checked on read against the session's composed REBAC schema.
        with system_context(reason="mti grant setup"):
            child = MtiChild.objects.create(title="Acme", detail="org")
            plain = MtiParent.objects.create(title="Plain")
            reader = user_model.objects.create(username="mti-reader")
            outsider = user_model.objects.create(username="mti-outsider")
        for row, xref in ((child, "child"), (plain, "plain"), (reader, "reader")):
            with system_context(reason="test.resources.ledger_seed"):
                MtiGrantLedger.objects.create(
                    source_addon="tests.resource_addon",
                    source_path="grants/010_demo.yaml",
                    tier=Resource.Tier.DEMO,
                    xref=xref,
                    content_hash="sha256:x",
                    target_model=type(row)._meta.label,
                    target_id=row.public_id,
                )
        entry = ResourceEntry.from_declaration(
            addon(tmp_path), "demo", {"path": "grants/010_demo.yaml", "kind": "grants"}
        )

        def _grant_row(xref: str, index: int) -> GrantRow:
            return GrantRow(
                entry=entry,
                resource=f"resource_addon.{xref}",
                relation="reader",
                subject="resource_addon.reader",
                index=index,
            )

        rows = (_grant_row("child", 1), _grant_row("plain", 2))
        with system_context(reason="mti grant materialize"):
            created, skipped = materialize_grant_groups(
                (GrantGroup(entry=entry, rows=rows),),
                ledger_model=MtiGrantLedger,
                addon_aliases=aliases,
            )

        # The child grant expands to two identities (child + parent); the plain grant
        # to one — three tuples materialize for the two grant rows.
        assert (created, skipped) == (3, 0)

        relationships = active_relationship_model()
        subject = to_subject_ref(reader)
        child_as_child = to_object_ref(child)
        parent_type = model_resource_type(MtiParent)
        assert parent_type is not None
        child_as_parent = ObjectRef(parent_type, child_as_child.resource_id)
        plain_ref = to_object_ref(plain)

        def _reader_tuple(resource: ObjectRef) -> bool:
            return relationships._default_manager.filter(
                resource_type=resource.resource_type,
                resource_id=resource.resource_id,
                relation="reader",
                subject_type=subject.subject_type,
                subject_id=subject.subject_id,
            ).exists()

        with system_context(reason="mti grant tuple assertions"):
            # The child grant lands on both identities the child row carries.
            assert _reader_tuple(child_as_child)
            assert _reader_tuple(child_as_parent)
            # The plain (non-MTI) grant writes exactly its one identity — no change.
            assert _reader_tuple(plain_ref)
            assert (
                relationships._default_manager.filter(resource_id=plain_ref.resource_id, relation="reader").count() == 1
            )

        # The subject reads the child row both as the child and through the parent
        # type a foreign key would scope on; the plain row reads through its type.
        for resource in (child_as_child, child_as_parent, plain_ref):
            assert backend().has_access(subject=subject, action="read", resource=resource)
        # No grant, no parent-typed read — the materialized tuple is what opens the edge.
        assert not backend().has_access(subject=to_subject_ref(outsider), action="read", resource=child_as_parent)


@pytest.mark.parametrize(
    ("parent_relation", "expected_parent"),
    [
        ("relation reviewer: auth/user", True),
        ("", False),
        ("relation reviewer: auth/group#member", False),
        ("relation reviewer: auth/user // rebac:field=created_by", False),
        ("relation reviewer: auth/user // rebac:const=1", False),
    ],
    ids=["shared", "child-only", "different-subject", "field-backed", "const-backed"],
)
@pytest.mark.django_db
def test_mti_grants_follow_ancestor_relation_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parent_relation: str, expected_parent: bool
) -> None:
    """Implicit ancestor grants require a compatible tuple-backed relation."""

    from rebac import ObjectRef, SubjectRef
    from rebac.backends.local import LocalBackend
    from rebac.schema import parse_zed

    from angee.resources import grants

    active = LocalBackend()
    install_schema(parse_zed(f"""
        definition auth/user {{}}
        definition auth/group {{ relation member: auth/user }}
        definition mtidemo/parent {{
            {parent_relation}
        }}
        definition mtidemo/child {{ relation reviewer: auth/user }}
    """), backend=active)
    child, parent = ObjectRef("mtidemo/child", "1"), ObjectRef("mtidemo/parent", "1")
    subject = SubjectRef.of("auth/user", "2")
    # Xref resolution and real MTI identity enumeration are covered by the
    # integration test above; exercise distinct native relation contracts here.
    monkeypatch.setattr(grants, "backend", lambda: active)
    monkeypatch.setattr(grants, "_resolve_resource_refs", lambda *args: [child, parent])
    monkeypatch.setattr(grants, "_resolve_subject", lambda *args: subject)
    row = GrantRow(
        entry=entry(tmp_path, {"path": "grants/demo.yaml", "kind": "grants"}),
        resource="resource_addon.child", relation="reviewer", subject="iam.reader", index=1,
    )

    tuples = _grant_tuples(row, ResourceLedger, {})
    assert [grant.resource for grant in tuples] == ([child, parent] if expected_parent else [child])
    assert all(grant.subject == subject and grant.relation == "reviewer" for grant in tuples)


@pytest.mark.django_db
def test_invalid_explicit_mti_grant_still_fails_native_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Filtering implicit ancestors must never silently discard a bad request."""

    from rebac import ObjectRef, SubjectRef
    from rebac.backends.local import LocalBackend
    from rebac.schema import parse_zed

    from angee.resources import grants

    active = LocalBackend()
    install_schema(parse_zed("""
        definition auth/user {}
        definition mtidemo/parent {}
        definition mtidemo/child {}
    """), backend=active)
    child, parent = ObjectRef("mtidemo/child", "1"), ObjectRef("mtidemo/parent", "1")
    monkeypatch.setattr(grants, "backend", lambda: active)
    monkeypatch.setattr(grants, "_resolve_resource_refs", lambda *args: [child, parent])
    monkeypatch.setattr(grants, "_resolve_subject", lambda *args: SubjectRef.of("auth/user", "2"))
    row = GrantRow(
        entry=entry(tmp_path, {"path": "grants/demo.yaml", "kind": "grants"}),
        resource="resource_addon.child", relation="unknown", subject="iam.reader", index=1,
    )

    tuples = _grant_tuples(row, ResourceLedger, {})
    assert [grant.resource for grant in tuples] == [child]
    with pytest.raises(ValueError, match="unknown"):
        active.write_relationships(tuples)


def _write_resource_files(tmp_path: Path) -> AppConfig:
    """Write a small resource set and return its declaring addon."""

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "010_base.importuser.csv").write_text(
        "_xref,username,first_name\nuser_alice,alice,Alice\n",
        encoding="utf-8",
    )
    (resource_dir / "020_base.importnote.yaml").write_text(
        "- _xref: note_framework_map\n"
        "  title: Framework map\n"
        "  created_by: resource_addon.user_alice\n"
        "  tags:\n"
        "    - composition\n"
        "    - resources\n",
        encoding="utf-8",
    )
    return addon(
        tmp_path,
        manifest={
            "master": (
                {"path": '010_base.importuser.csv'},
                {"path": '020_base.importnote.yaml'},
            ),
            "install": (),
            "demo": (),
        },
    )


def test_resource_factory_defaults_and_model_declared_native_subclass(tmp_path: Path) -> None:
    """The selected native subclass retains the shared xref and ledger contract."""

    class CustomResource(AngeeResource):
        def before_import_row(self, row: Any, **kwargs: Any) -> None:
            super().before_import_row(row, **kwargs)

    class DefaultModel(AngeeModel):
        name = models.CharField(max_length=30)

        class Meta:
            abstract = True

    class SelectedModel(ResourceLoadMixin, DefaultModel):
        resource_class = CustomResource

        class Meta:
            abstract = True

    source = entry(tmp_path, {"path": "resources/model.yaml"})
    default = build_resource(DefaultModel, source, ledger_model=ResourceLedger, addon_aliases={})
    selected = build_resource(SelectedModel, source, ledger_model=ResourceLedger, addon_aliases={})
    assert isinstance(default, AngeeResource)
    assert not isinstance(default, CustomResource)
    assert isinstance(selected, CustomResource)
    assert selected._meta.model is SelectedModel
    assert selected._meta.instance_loader_class is default._meta.instance_loader_class
    assert selected.fields["_xref"].readonly
    assert selected._meta.store_instance and selected._meta.report_skipped

    class InvalidModel(ResourceLoadMixin, DefaultModel):
        resource_class = object  # type: ignore[assignment]  # Negative test: reject a non-resource class.

        class Meta:
            abstract = True

    with pytest.raises(ImproperlyConfigured, match="must subclass AngeeResource"):
        build_resource(InvalidModel, source, ledger_model=ResourceLedger, addon_aliases={})


def test_empty_structured_entry_retains_its_facet_model(tmp_path: Path) -> None:
    """An empty declaration still reaches native hooks to reconcile omissions."""

    (tmp_path / "rows.yaml").write_text("_meta: {model: workflows.Step}\nrows: []\n")
    (group,) = entry(tmp_path, {"path": "rows.yaml"}).read_groups()
    assert group.model_label == "workflows.Step"
    assert group.dataset.headers == ["_xref"]
    assert len(group.dataset) == 0
    assert group.source_rows == []


def _content_type_seed(tmp_path: Path, rows: list[dict[str, Any]]) -> AppConfig:
    """Write one ``ContentTypeRow`` seed and return the addon that owns it."""

    payload = {"_meta": {"model": ContentTypeRow._meta.label}, "rows": rows}
    (tmp_path / "resources").mkdir(exist_ok=True)
    (tmp_path / "resources" / "rows.yaml").write_text(yaml.safe_dump(payload), encoding="utf-8")
    return addon(tmp_path, manifest={"master": ({"path": "rows.yaml"},)})


def test_only_content_type_relations_take_model_label_widgets(tmp_path: Path) -> None:
    """Relations to ContentType take label widgets; every other relation keeps a ledger-bound xref widget."""

    ledger = apps.get_model("resources", "Resource")
    source = entry(tmp_path, {"path": "rows.yaml"})
    resource = build_resource(ContentTypeRow, source, ledger_model=ledger, addon_aliases={})
    content_type, content_types, parent = (
        resource.fields[name].widget for name in ("content_type", "content_types", "parent")
    )

    assert isinstance(content_type, ContentTypeForeignKeyWidget)
    assert isinstance(content_types, ContentTypeManyToManyWidget)
    assert not isinstance(content_type, XrefWidgetMixin) and not isinstance(content_types, XrefWidgetMixin)
    assert isinstance(parent, XrefForeignKeyWidget) and parent.ledger_model is ledger
    assert isinstance(AngeeResource.get_m2m_widget(Group._meta.get_field("permissions"))(), XrefManyToManyWidget)
    with pytest.raises(ValueError, match="model labels must be strings"):
        content_type.clean(5)


@pytest.mark.django_db
def test_content_type_relations_load_from_model_labels(tmp_path: Path) -> None:
    """A FK takes one label and an M2M a list or scalar, beside an ordinary xref relation."""

    listed_row = {
        "_xref": "listed",
        "name": "Listed",
        "content_type": "auth.Group",
        "content_types": ["auth.Group", "auth.permission"],
    }
    scalar_row = {"_xref": "scalar", "name": "Scalar", "content_types": "auth.Group", "parent": "resource_addon.listed"}
    owner = _content_type_seed(tmp_path, [listed_row, scalar_row])
    ledger = apps.get_model("resources", "Resource")
    group, permission = (ContentType.objects.get_for_model(model) for model in (Group, Permission))

    with system_context(reason="content-type label seed"):
        result = ledger.objects.load_addons((owner,), tiers=[Resource.Tier.MASTER])
        listed = ContentTypeRow._default_manager.get(name="Listed")
        scalar = ContentTypeRow._default_manager.get(name="Scalar")

        assert result.created == 2
        assert listed.content_type == group
        assert set(listed.content_types.all()) == {group, permission}
        assert scalar.content_type is None
        assert list(scalar.content_types.all()) == [group]
        assert scalar.parent == listed


@pytest.mark.django_db
@pytest.mark.parametrize("column", ["content_type", "content_types"])
def test_unknown_content_type_label_fails_its_row(tmp_path: Path, column: str) -> None:
    """An unknown label fails the load through the native row diagnostics, naming the row and value."""

    known_row = {"_xref": "known", "name": "Known", column: "auth.Group"}
    broken_row = {"_xref": "broken", "name": "Broken", column: "auth.Missing"}
    owner = _content_type_seed(tmp_path, [known_row, broken_row])
    ledger = apps.get_model("resources", "Resource")

    with system_context(reason="unknown content-type label"):
        with pytest.raises(ResourceLoadError) as raised:
            ledger.objects.load_addons((owner,), tiers=[Resource.Tier.MASTER])

        message = str(raised.value)
        assert "Unknown model label 'auth.Missing'." in message
        assert ": 2: " in message and "'_xref': 'broken'" in message
        assert not ContentTypeRow._default_manager.exists()
        assert not ledger.objects.filter(source_addon=owner.name).exists()


@pytest.mark.django_db
def test_content_type_label_rows_hash_labels_not_ids(tmp_path: Path) -> None:
    """Replays write nothing, and the same seed hashes the same under other content-type ids."""

    label = ContentTypeRow._meta.label
    row = {"_xref": "row", "name": "Row", "content_type": label, "content_types": [label, "auth.Group"]}
    owner = _content_type_seed(tmp_path, [row])
    ledger = apps.get_model("resources", "Resource")
    tables = tuple(
        connection.ops.quote_name(model._meta.db_table)
        for model in (ContentTypeRow, ContentTypeRow.content_types.through, ledger)
    )

    try:
        with system_context(reason="content-type label hashes"):
            ledger.objects.load_addons((owner,), tiers=[Resource.Tier.MASTER])
            seeded_hash = ledger.objects.get(source_addon=owner.name, xref="row").content_hash
            with CaptureQueriesContext(connection) as queries:
                replay = ledger.objects.load_addons((owner,), tiers=[Resource.Tier.MASTER])

            assert (replay.loaded, replay.skipped) == (0, 1)
            assert not [
                query["sql"]
                for query in queries
                if statement_startswith(query["sql"], ("INSERT", "UPDATE", "DELETE"))
                and any(table in query["sql"] for table in tables)
            ]

            # A fresh database assigns the same label another content-type id; the
            # savepoint gives the session's ids back.
            with transaction.atomic():
                previous_id = ContentType.objects.get_for_model(ContentTypeRow).pk
                ledger.objects.filter(source_addon=owner.name).delete()
                ContentTypeRow._default_manager.all().delete()
                Permission.objects.filter(content_type_id=previous_id).delete()
                # A content-type delete through the ORM collects every registered model
                # relating to content types, including other modules' unmigrated test models.
                with connection.cursor() as cursor:
                    cursor.execute(
                        f"DELETE FROM {connection.ops.quote_name(ContentType._meta.db_table)} WHERE id = %s",
                        [previous_id],
                    )
                ContentType.objects.clear_cache()
                ledger.objects.load_addons((owner,), tiers=[Resource.Tier.MASTER])

                assert ContentTypeRow._default_manager.values_list("content_type", flat=True).get() != previous_id
                assert ledger.objects.get(source_addon=owner.name, xref="row").content_hash == seeded_hash
                transaction.set_rollback(True)
    finally:
        # Later tests start from the session's warm content-type cache.
        prime_content_types()


@pytest.mark.django_db
def test_to_field_foreign_key_stores_and_renders_its_target_column(tmp_path: Path) -> None:
    """An xref names a ``to_field`` foreign key's row by its target column; an ordinary one keeps the pk."""

    (tmp_path / "resources").mkdir()
    for name, model, rows in (
        ("kinds.yaml", ActivityType, [{"xref": "follow_up", "fields": {"key": "follow-up", "name": "Follow up"}}]),
        ("tasks.yaml", Task, [
            {"xref": "plan", "fields": {"title": "Plan the visit"}},
            {"xref": "ring", "fields": {
                "title": "Ring back", "parent": "resource_addon.plan", "activity_type": "resource_addon.follow_up",
            }},
        ]),
    ):
        payload = {"_meta": {"model": model._meta.label}, "rows": rows}
        (tmp_path / "resources" / name).write_text(yaml.safe_dump(payload), encoding="utf-8")
    owner = addon(tmp_path, manifest={"master": ({"path": "kinds.yaml"}, {"path": "tasks.yaml"})})
    ledger = apps.get_model("resources", "Resource")

    with system_context(reason="test.resources.to_field_load"):
        result = ledger.objects.load_addons((owner,), tiers=[Resource.Tier.MASTER])
        kind = ActivityType.objects.get(key="follow-up")
        plan, ring = (Task.objects.get(title=title) for title in ("Plan the visit", "Ring back"))

    assert result.created == 3
    assert (ring.activity_type_id, ring.parent_id) == ("follow-up", plan.pk)
    aliases = {"resource_addon": owner.name, owner.name: owner.name}
    source = entry(tmp_path, {"path": "tasks.yaml"}, owner=owner)
    resource = build_resource(Task, source, ledger_model=ledger, addon_aliases=aliases)
    # Export renders the stored columns, so the row round-trips to what the xref resolved.
    assert resource.fields["activity_type"].export(ring) == "follow-up"
    assert resource.fields["parent"].export(ring) == plan.pk
    # A widget bound to the relation itself (no ``_id`` attribute) returns the row and renders its key.
    widget = AngeeResource.get_fk_widget(Task._meta.get_field("activity_type"))()
    widget.ledger_model, widget.addon_aliases = ledger, aliases
    xref_row = {"activity_type": "resource_addon.follow_up"}
    with system_context(reason="test.resources.to_field_widget"):
        assert widget.clean(xref_row["activity_type"]) == kind
        assert resource._row_matches_condition(xref_row, models.Q(activity_type=kind))
    assert widget.render(kind) == "follow-up"
