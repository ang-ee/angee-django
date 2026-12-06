"""The additive REBAC-schema extension seam (``angee.base.build``).

A consumer addon contributes relations and permission arms to a definition owned
by another addon through a sibling ``permissions.extends.zed`` fragment, instead
of editing the owner's ``permissions.zed``. These tests pin the merge semantics
(carries the relation, unions the arm, fails fast on collision / missing target /
uniquely owned declarations, deterministic), the round-trip renderer, and the full wiring:
emit + repoint + ``rebac sync`` so a tuple on the contributed relation resolves
through the local evaluator.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management import call_command
from rebac import RelationshipTuple, system_context, to_subject_ref, write_relationships
from rebac.backends import backend
from rebac.schema.parser import parse_zed, validate_schema
from rebac.types import ObjectRef

from angee.base.build import (
    SchemaExtensionError,
    extension_source_map,
    merged_schema_relpath,
    merged_schemas,
    render_zed,
)
from angee.base.permissions import declared_schema_path
from angee.base.testing.permissions import bind_test_permissions as _apply_emitted_schema_paths
from angee.base.testing.permissions import installed_field_owners
from angee.base.testing.permissions import permission_addon as _addon
from angee.base.testing.permissions import permissions_extension_addon as _contrib_addon
from tests.conftest import make_addon

User = get_user_model()

_BASE = """
// @rebac_package: base
// @rebac_schema_revision: 5
definition auth/user {}
definition demo/thing {
    relation owner: auth/user

    permission read = owner
    permission write = owner
}
"""


def _base_addon(tmp_path: Path, text: str = _BASE) -> SimpleNamespace:
    return _addon(tmp_path, "base", "permissions.zed", text)


# ---------- merge semantics ----------


def test_dormant_without_fragments(tmp_path: Path) -> None:
    """With no ``permissions.extends.zed`` the seam is a no-op."""

    base = _base_addon(tmp_path)
    assert merged_schemas([base]) == {}
    assert extension_source_map([base]) == {}


def test_merge_carries_relation_and_unions_arm(tmp_path: Path) -> None:
    """A contribution adds its relation and unions its arm into the base permission."""

    base = _base_addon(tmp_path)
    contrib = _contrib_addon(
        tmp_path,
        "definition demo/thing {\n    relation reviewer: auth/user\n    permission read = reviewer\n}\n",
    )
    merged = merged_schemas([base, contrib])
    assert set(merged) == {"base"}

    definition = merged["base"].get_definition("demo/thing")
    assert {relation.name for relation in definition.relations} == {"owner", "reviewer"}

    read = next(p for p in definition.permissions if p.name == "read")
    # base `owner` is preserved and `reviewer` is unioned in; `write` is untouched.
    assert _render_expr_names(read) == {"owner", "reviewer"}
    write = next(p for p in definition.permissions if p.name == "write")
    assert _render_expr_names(write) == {"owner"}
    assert not validate_schema(merged["base"])


def test_merge_validates_references_across_owning_packages(tmp_path: Path) -> None:
    base = _base_addon(tmp_path, """
definition demo/thing {
    relation group: demo/group
    permission read = group->member
}
""")
    groups = _addon(tmp_path, "groups", "permissions.zed", """
definition auth/user {}
definition demo/group { relation member: auth/user }
""")
    fragment = _contrib_addon(tmp_path, "definition demo/thing { permission write = group->member }")

    merged = merged_schemas([base, groups, fragment])

    assert set(merged) == {"base"}
    assert {definition.resource_type for definition in merged["base"].definitions} == {"demo/thing"}
    with pytest.raises(SchemaExtensionError, match="demo/group"):
        merged_schemas([base, fragment])


@pytest.mark.parametrize("relation", ["demo/group#member", "demo/group:*"])
def test_merge_refuses_wildcard_subject_sets_and_arrow_sources(tmp_path: Path, relation: str) -> None:
    base = _base_addon(tmp_path, """
definition auth/user {}
definition demo/group { relation member: auth/user:* }
definition demo/thing { permission read = nil }
""")
    expression = "viewer->member" if relation.endswith(":*") else "viewer"
    fragment = _contrib_addon(tmp_path, f"""
definition demo/thing {{
    relation viewer: {relation}
    permission read = {expression}
}}
""")
    with pytest.raises(SchemaExtensionError):
        merged_schemas([base, fragment])


def _render_expr_names(permission: object) -> set[str]:
    """Collect the relation/permission names an expression references."""

    from rebac.schema.ast import PermArrow, PermBinOp, PermNil, PermRef

    def walk(expr: object) -> set[str]:
        if isinstance(expr, PermRef):
            return {expr.name}
        if isinstance(expr, PermArrow):
            return {expr.via}
        if isinstance(expr, PermBinOp):
            return walk(expr.left) | walk(expr.right)
        if isinstance(expr, PermNil):
            return set()
        return set()

    return walk(permission.expression)


def test_missing_target_fails_fast(tmp_path: Path) -> None:
    """Extending a definition no installed package declares is an error."""

    base = _base_addon(tmp_path)
    contrib = _contrib_addon(
        tmp_path,
        "definition demo/absent {\n    relation reviewer: auth/user\n}\n",
    )
    with pytest.raises(SchemaExtensionError, match="demo/absent"):
        merged_schemas([base, contrib])


def test_relation_collision_fails_fast(tmp_path: Path) -> None:
    """A contributed relation cannot collide with a base relation."""

    base = _base_addon(tmp_path)
    contrib = _contrib_addon(
        tmp_path,
        "definition demo/thing {\n    relation owner: auth/user\n}\n",
    )
    with pytest.raises(SchemaExtensionError, match="owner"):
        merged_schemas([base, contrib])


def test_two_contributors_same_relation_collides(tmp_path: Path) -> None:
    """Two fragments contributing the same relation name is a hard collision."""

    base = _base_addon(tmp_path)
    first = _contrib_addon(
        tmp_path,
        "definition demo/thing {\n    relation reviewer: auth/user\n}\n",
        name="contrib_a",
    )
    second = _contrib_addon(
        tmp_path,
        "definition demo/thing {\n    relation reviewer: auth/user\n}\n",
        name="contrib_b",
    )
    with pytest.raises(SchemaExtensionError, match="reviewer"):
        merged_schemas([base, first, second])


def test_fragment_introduces_its_owned_permission_without_a_base_placeholder(tmp_path: Path) -> None:
    """An optional capability owns its permission declaration beside its contributed relation."""

    base = _base_addon(tmp_path)
    contrib = _contrib_addon(
        tmp_path,
        "definition demo/thing { relation reviewer: auth/user permission approve = reviewer }",
    )
    definition = merged_schemas([base, contrib])["base"].get_definition("demo/thing")
    approve = next(permission for permission in definition.permissions if permission.name == "approve")
    assert _render_expr_names(approve) == {"reviewer"}
    assert {permission.name for permission in definition.permissions} == {"read", "write", "approve"}


def test_two_contributors_cannot_introduce_the_same_permission(tmp_path: Path) -> None:
    base = _base_addon(tmp_path)
    first = _contrib_addon(
        tmp_path, "definition demo/thing { permission approve = owner }", name="contrib_a",
    )
    second = _contrib_addon(
        tmp_path, "definition demo/thing { permission approve = owner }", name="contrib_b",
    )
    with pytest.raises(SchemaExtensionError, match="approve.*already declared"):
        merged_schemas([base, first, second])


@pytest.mark.parametrize("name", ["owner", "reviewer"])
def test_new_permission_cannot_collide_with_a_base_or_contributed_relation(tmp_path: Path, name: str) -> None:
    base = _base_addon(tmp_path)
    contrib = _contrib_addon(
        tmp_path,
        f"definition demo/thing {{ relation reviewer: auth/user permission {name} = owner }}",
    )
    with pytest.raises(SchemaExtensionError, match=name):
        merged_schemas([base, contrib])


def test_new_permission_references_still_pass_native_final_validation(tmp_path: Path) -> None:
    base = _base_addon(tmp_path)
    contrib = _contrib_addon(tmp_path, "definition demo/thing { permission approve = reviewre }")
    with pytest.raises(SchemaExtensionError, match="reviewre"):
        merged_schemas([base, contrib])


def test_new_permission_order_is_deterministic_and_existing_arms_remain_native(tmp_path: Path) -> None:
    base = _base_addon(tmp_path)
    first = _contrib_addon(
        tmp_path, "definition demo/thing { permission approve = owner }", name="contrib_a",
    )
    second = _contrib_addon(
        tmp_path,
        "definition demo/thing { relation reviewer: auth/user permission audit = reviewer permission read = reviewer }",
        name="contrib_b",
    )
    rendered = render_zed("base", merged_schemas([base, first, second])["base"])
    assert rendered == render_zed("base", merged_schemas([base, second, first])["base"])
    definition = parse_zed(rendered).get_definition("demo/thing")
    read = next(permission for permission in definition.permissions if permission.name == "read")
    assert _render_expr_names(read) == {"owner", "reviewer"}


def test_merge_is_deterministic(tmp_path: Path) -> None:
    """Two contributors merge in sorted composition order, byte-stable."""

    base = _base_addon(tmp_path)
    first = _contrib_addon(
        tmp_path,
        "definition demo/thing {\n    relation auditor: auth/user\n    permission read = auditor\n}\n",
        name="contrib_a",
    )
    second = _contrib_addon(
        tmp_path,
        "definition demo/thing {\n    relation reviewer: auth/user\n    permission read = reviewer\n}\n",
        name="contrib_b",
    )
    rendered = render_zed("base", merged_schemas([base, first, second])["base"])
    # Order of contributors on input must not change the output.
    assert rendered == render_zed("base", merged_schemas([base, second, first])["base"])
    assert "@rebac_extended_by: contrib_a@0, contrib_b@0" in rendered
    assert not validate_schema(parse_zed(rendered))


# ---------- renderer round-trip ----------


def test_render_round_trips_a_real_backed_schema() -> None:
    """The emitter re-parses to the same relations/backing/permissions.

    ``scopedemo`` exercises field-backed (``rebac:field``), const
    (``rebac:const``), and subject-union relations — the shapes a naive renderer
    drops.
    """

    source = Path(apps.get_app_config("scopedemo").path) / "permissions.zed"
    schema = parse_zed(source.read_text(encoding="utf-8"))
    reparsed = parse_zed(render_zed("tests.scopedemo", schema))
    dependencies = parse_zed("""
definition auth/user {}
definition auth/group { relation member: auth/user }
definition angee/role { relation member: auth/user | auth/group#member }
""")
    reparsed.definitions.extend(dependencies.definitions)
    assert not validate_schema(reparsed)

    original = schema.get_definition("scopedemo/scope")
    roundtripped = reparsed.get_definition("scopedemo/scope")
    assert {r.name for r in roundtripped.relations} == {r.name for r in original.relations}
    for relation in original.relations:
        emitted = next(r for r in roundtripped.relations if r.name == relation.name)
        assert emitted.backing == relation.backing
        assert set(emitted.allowed_subjects) == set(relation.allowed_subjects)
        assert emitted.with_expiration == relation.with_expiration
    assert {p.name for p in roundtripped.permissions} == {p.name for p in original.permissions}


def test_agents_tool_grants_accept_user_group_and_role_subjects() -> None:
    """Catalogue-backed tool grants accept live selections and independent subjects."""

    source = Path(apps.get_app_config("agents").path) / "permissions.zed"
    schema = parse_zed(source.read_text(encoding="utf-8"))

    agent = schema.get_definition("agents/agent")
    actor = next(relation for relation in agent.relations if relation.name == "actor")
    assert {(subject.type, subject.id, subject.relation) for subject in actor.allowed_subjects} == {
        ("auth/user", "", "")
    }

    grant = schema.get_definition("agents/tool_grant")
    assert "selected_agent" in {relation.name for relation in grant.relations}
    assert 'rebac:field={"path":"agents__user"}' in source.read_text(encoding="utf-8")
    grantee = next(relation for relation in grant.relations if relation.name == "grantee")
    assert {(subject.type, subject.id, subject.relation) for subject in grantee.allowed_subjects} == {
        ("auth/user", "", ""),
        ("auth/group", "", "member"),
    }
    role = next(relation for relation in grant.relations if relation.name == "role")
    assert {(subject.type, subject.id, subject.relation) for subject in role.allowed_subjects} == {
        ("agents/toolrole", "", ""),
    }
    use = next(permission for permission in grant.permissions if permission.name == "use")
    assert {"grantee", "role"} <= _render_expr_names(use)


# ---------- full wiring: emit + repoint + sync + resolve ----------


@pytest.fixture
def _restore_scopedemo_schema():
    """Save/restore ``scopedemo``'s ``rebac_schema`` so the repoint stays scoped."""

    scopedemo = apps.get_app_config("scopedemo")
    sentinel = object()
    original = getattr(scopedemo, "rebac_schema", sentinel)
    yield scopedemo
    if original is sentinel:
        if hasattr(scopedemo, "rebac_schema"):
            delattr(scopedemo, "rebac_schema")
    else:
        scopedemo.rebac_schema = original


@pytest.mark.django_db
def test_contributed_relation_syncs_and_resolves(tmp_path: Path, _restore_scopedemo_schema) -> None:
    """``tests.extcontrib`` extends ``scopedemo/doc``; the merged schema syncs and a
    ``reviewer`` tuple resolves ``read`` through the local evaluator."""

    app_configs = list(apps.get_app_configs())
    runtime_dir = tmp_path / "runtime"

    # The composer/Runtime seam, driven directly (bare test settings skip the composer):
    # emit the merged zed, then repoint the owning app at it.
    source_map = extension_source_map(app_configs, field_owners=installed_field_owners(app_configs))
    assert merged_schema_relpath("tests.scopedemo") in source_map
    _apply_emitted_schema_paths(app_configs, runtime_dir, sources=source_map)

    scopedemo = _restore_scopedemo_schema
    assert scopedemo.rebac_schema == (runtime_dir / merged_schema_relpath("tests.scopedemo")).resolve()

    call_command("rebac", "sync", verbosity=0)

    from rebac.models import SchemaDefinition

    definition = SchemaDefinition.objects.get(resource_type="scopedemo/doc")
    assert definition.relations.filter(name="reviewer").exists()

    reviewer = User.objects.create_user(username="reviewer", email="reviewer@example.com")
    outsider = User.objects.create_user(username="outsider", email="outsider@example.com")
    from tests.scopedemo.models import Scope, ScopedDoc

    with system_context(reason="test contributed relation target"):
        scope = Scope.objects.create(name="Contributed relation")
        doc_row = ScopedDoc.objects.create(scope=scope, title="Contributed relation")
    doc = ObjectRef(resource_type="scopedemo/doc", resource_id=str(doc_row.pk))
    write_relationships([RelationshipTuple(resource=doc, relation="reviewer", subject=to_subject_ref(reviewer))])

    assert backend().check_access(subject=to_subject_ref(reviewer), action="read", resource=doc)
    assert not backend().check_access(subject=to_subject_ref(outsider), action="read", resource=doc)


@pytest.mark.parametrize("declaration", [None, "custom.zed", "absolute"])
def test_custom_base_sources_survive_repeated_composition(tmp_path, declaration):
    base = _base_addon(tmp_path)
    if declaration is not None:
        source = Path(base.path) / "custom.zed"
        (Path(base.path) / "permissions.zed").rename(source)
        base.rebac_schema = str(source) if declaration == "absolute" else declaration
    else:
        base.rebac_schema = None
    contrib = _contrib_addon(
        tmp_path,
        "definition demo/thing { relation viewer: auth/user permission read = viewer }",
    )
    configs = [base, contrib]
    expected = extension_source_map(configs)
    runtime = tmp_path / "runtime"
    # Repointing precedes emission during first composition.
    _apply_emitted_schema_paths(configs, runtime, sources=expected)
    assert extension_source_map(configs) == expected
    for relative, text in expected.items():
        output = runtime / relative
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text)
    _apply_emitted_schema_paths(configs, runtime, sources=expected)
    assert extension_source_map(configs) == expected
    schema = merged_schemas(configs)["base"]
    assert len(schema.get_definition("demo/thing").relations) == 2


def test_render_retains_authored_metadata_and_directives():
    schema = parse_zed(
        "// @rebac_package_version: 4.2\nuse typechecking\ndefinition demo/item { permission read = anonymous }"
    )
    output = parse_zed(render_zed("demo", schema))
    assert output.headers["rebac_package_version"] == "4.2"
    assert output.directives == schema.directives
    assert "rebac_package" not in schema.headers


def test_declared_source_rewrites_do_not_leave_stale_field_gates(tmp_path, monkeypatch):
    from angee.base.permissions import declared_rebac_definition
    from tests.scopedemo.models import Scope

    config = apps.get_app_config(Scope._meta.app_label)
    path = tmp_path / "effective.zed"
    monkeypatch.setattr(config, "rebac_schema", str(path), raising=False)
    path.write_text("definition scopedemo/scope { permission read = anonymous }")
    first = declared_rebac_definition(Scope)
    assert [p.name for p in first.permissions] == ["read"]
    path.write_text("definition scopedemo/scope { permission read = anonymous permission read__name = nil }")
    second = declared_rebac_definition(Scope)
    assert [p.name for p in second.permissions] == ["read", "read__name"]


def test_native_permission_path_wins_over_convention(tmp_path):
    """The native AppConfig declaration stays authoritative after repeated effective binding."""

    base = make_addon(name="base", label="base", path=Path(_base_addon(tmp_path).path))
    custom = Path(base.path) / "authored.zed"
    custom.write_text(_BASE.replace("demo/thing", "demo/custom"))
    base.rebac_schema = "authored.zed"
    contrib = _contrib_addon(
        tmp_path,
        "definition demo/custom { relation viewer: auth/user permission read = viewer }",
    )
    configs = [base, contrib]
    sources = extension_source_map(configs)
    _apply_emitted_schema_paths(configs, tmp_path / "runtime", sources=sources)
    assert extension_source_map(configs) == sources
    assert "demo/custom" in sources[merged_schema_relpath("base")]
    assert "demo/thing" not in sources[merged_schema_relpath("base")]


def test_missing_native_permission_source_is_absent_without_fragments(tmp_path):
    """Native schema discovery treats a missing declared source as absent."""


    base = make_addon(name="base", label="base", path=Path(_base_addon(tmp_path).path))
    base.rebac_schema = "missing.zed"
    assert declared_schema_path(base) is None
    assert extension_source_map([base]) == {}



def test_emitted_wiring_preserves_an_explicit_external_native_source(tmp_path):
    base = make_addon(name="base", label="base", path=Path(_base_addon(tmp_path).path))
    external = tmp_path / "outside.zed"
    external.write_text(_BASE.replace("demo/thing", "demo/external"))
    base.rebac_schema = external

    _apply_emitted_schema_paths([base], tmp_path / "runtime", sources={})

    assert base.rebac_schema == external.resolve()
    assert declared_schema_path(base) == external.resolve()
    assert extension_source_map([base]) == {}


def test_native_permission_source_rejects_a_directory(tmp_path):
    """A declared directory remains a configuration error under native discovery."""

    base = _base_addon(tmp_path)
    directory = Path(base.path) / "directory.zed"
    directory.mkdir()
    base.rebac_schema = directory
    with pytest.raises(IsADirectoryError, match="REBAC schema source is not a file"):
        extension_source_map([base])


def test_permission_binding_does_not_repeat_merge(tmp_path, monkeypatch):
    """Binding uses the exact rendered map, without parsing source files again."""

    import angee.base.build as permissions

    base = _base_addon(tmp_path)
    contrib = _contrib_addon(tmp_path, "definition demo/thing { permission read = anonymous }")
    configs = [base, contrib]
    sources = extension_source_map(configs)
    monkeypatch.setattr(permissions, "merged_schemas", lambda _: pytest.fail("binding remerged schemas"))
    _apply_emitted_schema_paths(configs, tmp_path / "runtime", sources=sources)
    assert base.rebac_schema == (tmp_path / "runtime" / merged_schema_relpath("base")).resolve()


def test_native_schema_binding_restores_source_when_extensions_are_removed(tmp_path):
    """Removing an extension cannot leave a native app pointing at pruned output."""

    base = _base_addon(tmp_path)
    contrib = _contrib_addon(tmp_path, "definition demo/thing { permission read = anonymous }")
    configs = [base, contrib]
    sources = extension_source_map(configs)
    _apply_emitted_schema_paths(configs, tmp_path / "runtime", sources=sources)
    _apply_emitted_schema_paths([base], tmp_path / "runtime", sources=extension_source_map([base]))
    assert Path(base.rebac_schema) == (Path(base.path) / "permissions.zed").resolve()


def test_native_schema_declaration_can_change_between_compositions(tmp_path):
    """A plain Django AppConfig retains its upstream declaration authority."""

    base = _base_addon(tmp_path)
    contrib = _contrib_addon(tmp_path, "definition demo/thing { permission read = anonymous }")
    sources = extension_source_map([base, contrib])
    _apply_emitted_schema_paths([base, contrib], tmp_path / "runtime", sources=sources)
    replacement = Path(base.path) / "replacement.zed"
    replacement.write_text(_BASE.replace("demo/thing", "demo/replacement"))
    base.rebac_schema = "replacement.zed"
    _apply_emitted_schema_paths([base], tmp_path / "runtime", sources=extension_source_map([base]))
    assert declared_schema_path(base) == replacement.resolve()


def test_native_schema_binding_restores_absent_source_when_extensions_are_removed(tmp_path):
    """An addon with no authored schema regains native absence after unbinding."""

    from rebac.schema import resolve_schema_path

    directory = tmp_path / "empty"
    directory.mkdir()
    config = SimpleNamespace(name="empty", label="empty", path=str(directory))
    runtime = tmp_path / "runtime"
    _apply_emitted_schema_paths(
        [config], runtime,
        sources={merged_schema_relpath("empty"): "definition demo/empty { permission read = anonymous }"},
    )
    assert resolve_schema_path(config) == runtime / merged_schema_relpath("empty")
    _apply_emitted_schema_paths([config], runtime, sources={})
    assert config.rebac_schema is None
    assert resolve_schema_path(config) is None


def test_native_schema_binding_restores_explicit_missing_source_without_fallback(tmp_path):
    """An explicit missing source must not enable the conventional schema on unbind."""

    from rebac.schema import resolve_schema_path

    base = _base_addon(tmp_path)
    base.rebac_schema = "missing.zed"
    assert resolve_schema_path(base) is None
    runtime = tmp_path / "runtime"
    _apply_emitted_schema_paths(
        [base], runtime,
        sources={merged_schema_relpath("base"): _BASE},
    )
    assert resolve_schema_path(base) == runtime / merged_schema_relpath("base")
    _apply_emitted_schema_paths([base], runtime, sources={})
    assert base.rebac_schema == "missing.zed"
    assert resolve_schema_path(base) is None
