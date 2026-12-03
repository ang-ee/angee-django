"""Which install entries a test host loads for an addon's statement sources."""

from types import SimpleNamespace

from angee.provenance.testing import statement_source_entries
from angee.resources.entries import ResourceEntry

PRINCIPALS = {"provenance.rule", "provenance.seed"}


def _install(*declarations: dict[str, object]) -> list[ResourceEntry]:
    owner = SimpleNamespace(name="tests.invented", label="invented")
    return [ResourceEntry.from_declaration(owner, "install", declaration) for declaration in declarations]


def test_a_rule_loads_with_the_grants_that_lean_only_on_it() -> None:
    """Grants that depend on another install row are ordinary install data and stay out with it."""

    rule, source_grants, rows, row_grants = _install(
        {"path": "install/010_provenance.rule.yaml", "adopt": "key"},
        {"path": "install/011_statement_source_grants.yaml", "kind": "grants",
         "depends_on": ["install/010_provenance.rule.yaml"]},
        {"path": "install/100_invented.note.yaml"},
        {"path": "install/120_invented.grants.yaml", "kind": "grants",
         "depends_on": ["install/100_invented.note.yaml", "install/010_provenance.rule.yaml"]},
    )
    assert statement_source_entries([rule, source_grants, rows, row_grants], PRINCIPALS) == (rule, source_grants)


def test_grants_that_depend_on_nothing_load_with_the_principals() -> None:
    seed, free_grants = _install(
        {"path": "install/010_provenance.seed.yaml"},
        {"path": "install/020_grants.yaml", "kind": "grants"},
    )
    assert statement_source_entries([seed, free_grants], PRINCIPALS) == (seed, free_grants)


def test_an_addon_without_a_principal_loads_nothing() -> None:
    rows, grants = _install(
        {"path": "install/100_invented.note.yaml"},
        {"path": "install/120_invented.grants.yaml", "kind": "grants"},
    )
    assert statement_source_entries([rows, grants], PRINCIPALS) == ()
