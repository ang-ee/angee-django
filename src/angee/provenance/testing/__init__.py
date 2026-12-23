"""Opt-in concrete changeset storage and principal loading for source-addon tests.

Install after ``angee.provenance``. Django's native test database setup owns
the ``provenance.Changeset`` table, just as it owns the resource testing ledger.
Production settings and serving code must not depend on this composition.
"""

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from django.apps import apps as django_apps
from django.conf import settings
from django.core.management import call_command
from django.test import override_settings


def statement_source_entries(install: Sequence[Any], principal_labels: Collection[str]) -> tuple[Any, ...]:
    """The install entries a test host loads for statement sources, of one addon's ``install`` entries.

    The entries of the principal models (``principal_labels``, lower-cased), and
    the grants entries that depend on nothing but those. A grants entry that
    depends on any other install row is the addon's ordinary install data, and
    is left out with the row it leans on. Empty when the addon declares no principal.
    """

    from angee.resources.entries import GRANT_KIND, EntryGraph

    principals = [
        entry for entry in install
        if entry.kind != GRANT_KIND and (entry.model or entry.infer_model_label()).lower() in principal_labels
    ]
    if not principals:
        return ()
    grants = [entry for entry in install if entry.kind == GRANT_KIND]
    return EntryGraph.from_entries([*principals, *grants]).closed()


def load_statement_sources() -> None:
    """Load the install-tier statement principals, and their grants, of installed addons.

    Every installed addon whose install tier declares a statement principal
    (a ``provenance.Rule``, ``Seed`` or ``Extractor``) loads, as a composed
    host's install tier would. Only the principals
    and the grants that depend on nothing else load (:func:`statement_source_entries`),
    never the addon's other install rows; an addon whose principals are already
    in the ledger is skipped.
    """

    from rebac import backend, system_context

    from angee.provenance.models import StatementPrincipal
    from angee.resources.entries import ResourceEntry, resource_manifest_for

    if "provenance" not in django_apps.app_configs:
        return
    resources = django_apps.get_model("resources", "Resource")
    principal_models = sorted(
        model._meta.label
        for model in django_apps.get_app_config("provenance").get_models()
        if issubclass(model, StatementPrincipal)
    )
    principal_labels = {label.lower() for label in principal_models}
    for addon in django_apps.get_app_configs():
        manifest = resource_manifest_for(addon)
        install = [ResourceEntry.from_declaration(addon, "install", declaration) for declaration in manifest["install"]]
        loaded = {entry.key for entry in statement_source_entries(install, principal_labels)}
        if not loaded or resources._base_manager.filter(
            source_addon=addon.name, tier="install", target_model__in=principal_models,
        ).exists():
            continue
        others = [":".join(entry.key) for entry in install if entry.key not in loaded]
        if backend().schema().get_definition("provenance/rule") is None:
            call_command("rebac", "sync", verbosity=0)
        excluded = [
            ":".join(ResourceEntry.from_declaration(addon, "master", declaration).key)
            for declaration in manifest["master"]
        ]
        with (
            system_context(reason=f"{addon.label}.testing.statement_sources"),
            override_settings(
                ANGEE_RESOURCE_EXCLUDED_ENTRIES=(*settings.ANGEE_RESOURCE_EXCLUDED_ENTRIES, *excluded, *others),
            ),
        ):
            resources.objects.load_addons((addon,), tiers=("install",))


def relationship_snapshot() -> tuple[list[Mapping[str, object]], list[Mapping[str, object]]]:
    """Read both stores' relationship rows, excluding grants on attribution rows."""
    from rebac.models import Relationship, RelationshipRegistry

    return (
        list(Relationship._base_manager.exclude(resource_type="provenance/changeset").order_by("pk").values()),
        list(
            RelationshipRegistry._base_manager.exclude(resource_fk__resource_type="provenance/changeset")
            .order_by("pk")
            .values()
        ),
    )
