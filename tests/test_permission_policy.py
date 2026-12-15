"""Startup declarations and request policy use their separate native authorities."""

import os
from contextvars import Context
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from django.apps import AppConfig, apps
from django.contrib.contenttypes.fields import GenericForeignKey
from django.core import checks
from django.core.checks.registry import registry
from django.db import models
from django.test.utils import isolate_apps
from rebac import current_evaluator, evaluator_scope
from rebac.mixins import RebacModelBase
from rebac.schema import parse_zed, render_zed

from angee.base import permissions
from angee.base.build import extension_source_map
from angee.base.checks import (
    check_parent_permission_drift,
    check_parent_permissions,
    check_parent_record_refs,
    closed_permission_name,
)
from angee.base.models.parent_access import ParentAccessMixin
from angee.base.models.refs import RecordRefMixin
from angee.base.permissions import (
    bind_rebac_schema,
    declared_rebac_definition,
    declared_rebac_schema,
    declared_schema_path,
    effective_rebac_definition,
    ensure_evaluator_scope,
)
from angee.base.testing.permissions import bind_test_permissions, permission_addon, permissions_extension_addon
from angee.graphql.access import is_gated_read_axis


@pytest.mark.parametrize("declared, pointer", [(False, None), (True, None), (True, "target"), (True, "parent")])
def test_generic_parent_requires_record_reference_declaration(declared, pointer):
    with isolate_apps():
        class ParentProbe(ParentAccessMixin, RecordRefMixin if declared else models.Model):
            parent_content_type = models.ForeignKey("contenttypes.ContentType", on_delete=models.PROTECT)
            parent_object_id = models.PositiveBigIntegerField()
            parent = GenericForeignKey("parent_content_type", "parent_object_id")
            record_ref_name = pointer

            class Meta:
                app_label = "probe"

        findings = check_parent_record_refs([SimpleNamespace(get_models=lambda: [ParentProbe])])
        assert [item.id for item in findings] == ([] if declared and pointer == "parent" else ["angee.E057"])


def test_thread_bound_parent_copy_names_its_source():
    models = [apps.get_model("messaging", name) for name in ("Thread", "Message", "Part", "ThreadAttachment")]
    models.append(apps.get_model("posts", "PostMetrics"))
    assert check_parent_record_refs([SimpleNamespace(get_models=lambda: models)]) == []
    assert apps.get_model("messaging", "Message").parent_copy_source() == "thread"
    assert apps.get_model("messaging", "Part").parent_copy_source() == "message__thread"
    assert apps.get_model("posts", "PostMetrics").parent_copy_source() == "message__thread"


def test_framework_generic_parents_declare_lifecycle_or_copy_owner():
    assert check_parent_record_refs() == []


@pytest.mark.parametrize("label, source", [
    ("tags.TagAssignment", "target"),
    ("extraction.Extraction", "target"),
    ("extraction.ExtractionSource", "extraction"),
    ("extraction.ExtractionPage", "extraction"),
    ("extraction.ExtractionPart", "extraction"),
])
def test_retained_parent_copy_preserves_the_distinct_record_pointer(label, source):
    model = apps.get_model(label)
    assert model.parent_copy_source() == source
    assert check_parent_record_refs([SimpleNamespace(get_models=lambda: [model])]) == []
    if label == "tags.TagAssignment":
        assert model.record_ref_name == "target"
    elif label == "extraction.ExtractionSource":
        assert model.record_ref_name == "record"


@pytest.mark.parametrize("name, allowed", [("read", True), ("read__direct", True), ("write__owner", True),
                                        ("read__", False), ("inspect", False)])
def test_closed_permissions_accept_qualified_names(name, allowed):
    assert closed_permission_name(name) is allowed


@pytest.mark.parametrize(
    "resource_type, permission_name, expected_ids",
    [
        ("projects/project", "inspect", []),
        ("storage/file", "read", []),
        ("storage/file", "inspect", ["angee.E055"]),
    ],
)
def test_e055_requires_closed_permission_names(monkeypatch, resource_type, permission_name, expected_ids):
    relations = "\n".join(f"relation parent__{i}: probe/parent" for i in range(7))
    arrows = " + ".join(f"parent__{i}->read" for i in range(7))
    schema = parse_zed(
        f"definition {resource_type} {{\n{relations}\npermission read__direct = {arrows}\n"
        f"permission {permission_name} = read__direct\n"
        "}\ndefinition probe/parent { permission read = authenticated }"
    )
    monkeypatch.setattr("angee.base.checks.declared_rebac_schema", lambda config: schema)
    errors = check_parent_permissions([SimpleNamespace(name="probe")])
    assert [error.id for error in errors] == expected_ids


def test_e056_accepts_framework_composition_without_database(monkeypatch):
    def forbid_backend():
        raise AssertionError("declaration check queried the policy backend")

    monkeypatch.setattr(permissions, "backend", forbid_backend)
    errors = check_parent_permission_drift()
    assert errors == [], "\n".join(str(error) for error in errors)
    assert sum(check is check_parent_permission_drift for check in registry.registered_checks) == 1
    assert checks.Tags.security in check_parent_permission_drift.tags


@pytest.mark.parametrize(
    "extended, direction",
    [
        (("read",), "narrower"),
        (("read__direct",), "wider"),
        (("read", "read__direct"), None),
    ],
    ids=["narrower", "wider", "matched"],
)
def test_e056_checks_effective_thread_extension(tmp_path, monkeypatch, extended, direction):
    config = apps.get_app_config("messaging")
    thread = apps.get_model("messaging", "Thread")
    baseline = check_parent_permission_drift([config])
    base = permission_addon(
        tmp_path,
        config.name,
        "permissions.zed",
        render_zed(declared_rebac_schema(config)) + "\ndefinition probe/parent { permission y = authenticated }\n",
    )
    contributed = "\n".join(f"permission {name} = x->y" for name in extended)
    fragment = permissions_extension_addon(
        tmp_path,
        f"""
definition messaging/thread {{
    relation x: probe/parent
    {contributed}
}}
""",
    )
    sources = extension_source_map([base, fragment])
    bind_test_permissions([base, fragment], tmp_path / "runtime", sources=sources)
    monkeypatch.setattr(config, "rebac_schema", base.rebac_schema)
    errors = [error for error in check_parent_permission_drift([config]) if error not in baseline]
    if direction is None:
        assert errors == []
    else:
        [error] = errors
        assert error.id == "angee.E056" and error.obj is thread
        problem = (
            "is narrower than the policy" if direction == "narrower"
            else "could not prove direct admission is within the policy"
        )
        assert problem in error.msg
        assert "messaging/thread#read" in error.msg and "x->y" in error.msg
        if direction == "narrower":
            assert "extend `read__direct` with the same arm" in error.hint


def test_e056_accepts_activity_intersections(monkeypatch):
    # write/comment use the explicit (read, assignee) conditional. The same
    # intersection inherited by read is bounded by its ordinary parent check.
    assert apps.get_model("projects", "Activity").conditional_permissions == {
        "write": ("read", "assignee"),
        "comment": ("read", "assignee"),
    }
    config = apps.get_app_config("projects")
    # This unit checks the base declaration; the composition test covers all
    # contributors, including any outstanding policy decisions.
    monkeypatch.setattr(config, "rebac_schema", declared_schema_path(config))
    assert check_parent_permission_drift([config]) == []


@pytest.fixture
def parent_access_check_model(tmp_path, monkeypatch):
    with isolate_apps("django.contrib.contenttypes") as isolated:

        class Child(ParentAccessMixin, metaclass=RebacModelBase):
            class Meta:
                app_label = "contenttypes"
                rebac_resource_type = "probe/child"

        config = isolated.get_app_config("contenttypes")
        path = tmp_path / "parent_access.zed"
        monkeypatch.setattr(config, "rebac_schema", path, raising=False)
        monkeypatch.setattr("angee.base.checks.apps", isolated)
        monkeypatch.setattr(permissions, "apps", isolated)

        def bind(
            expression,
            *,
            direct="nil",
            direct_name="read__direct",
            alias="local + other",
            parent="write",
            conditional=None,
            backing="parent",
            extra_relations="",
            parent_schema=None,
        ):
            Child.parent_permissions = {"read": parent} if parent else {}
            Child.direct_permissions = {"read": direct_name} if direct_name else {}
            Child.conditional_permissions = {"read": conditional} if conditional else {}
            parent_schema = (
                parent_schema
                or """
definition probe/parent {
    relation viewer: auth/user
    relation writer: auth/user
    permission read = viewer + write
    permission write = writer
}
"""
            )
            path.write_text(f"""
definition auth/user {{}}
{parent_schema}
definition probe/other_parent {{
    relation writer: auth/user
    permission write = writer
}}
definition probe/child {{
    relation anchor: probe/parent // rebac:field={backing}
    relation parent__unbacked: probe/parent
    relation local: auth/user
    relation other: auth/user
    {extra_relations}
    permission read = {expression}
    permission read__direct = {direct}
    permission read__alias = {alias}
}}
""")
            return Child, config

        yield bind


@pytest.mark.parametrize("bounded_only", [False, True], ids=["unbounded", "bounded"])
@pytest.mark.parametrize(
    "mapping, value",
    [
        ("parent_permissions", "write"),
        ("direct_permissions", "local"),
        ("conditional_permissions", ("read", "local")),
    ],
    ids=["parent", "direct", "conditional"],
)
def test_e056_refuses_undeclared_mapped_verbs(parent_access_check_model, bounded_only, mapping, value):
    model, config = parent_access_check_model("anchor->write", direct_name=None)
    model.parent_bounded_only = bounded_only
    setattr(model, mapping, {**getattr(model, mapping), "delete": value})

    [error] = check_parent_permission_drift([config])

    assert error.id == "angee.E056" and error.obj is model
    assert "probe/child#delete" in error.msg and "not declared" in error.msg


@pytest.mark.parametrize("bounded_only", [False, True], ids=["unbounded", "bounded"])
def test_e056_refuses_mapped_verbs_without_a_definition(parent_access_check_model, bounded_only):
    model, config = parent_access_check_model("anchor->write", direct_name=None)
    model.parent_bounded_only = bounded_only
    config.rebac_schema.write_text("definition probe/unrelated {}")

    [error] = check_parent_permission_drift([config])

    assert error.id == "angee.E056" and error.obj is model
    assert "probe/child#read" in error.msg and "not declared" in error.msg


@pytest.mark.parametrize(
    "mapping, value",
    [("direct_permissions", "read__direct"), ("conditional_permissions", ("read", "local"))],
    ids=["direct", "conditional"],
)
def test_e056_refuses_bounded_only_extra_mappings(parent_access_check_model, mapping, value):
    model, config = parent_access_check_model("anchor->write", direct="local", direct_name=None)
    model.parent_bounded_only = True
    setattr(model, mapping, {"read": value})

    [error] = check_parent_permission_drift([config])

    assert error.id == "angee.E056" and error.obj is model
    assert "bounded-only" in error.msg and mapping in error.msg


@pytest.mark.parametrize("permission", ["read", "comment", "write"])
def test_e056_proves_nested_parent_arrows(parent_access_check_model, permission):
    _, config = parent_access_check_model(
        f"anchor->{permission} + anchor->manage",
        parent=permission,
        parent_schema="""
definition probe/middle {
    relation viewer: auth/user
    relation commenter: auth/user
    relation editor: auth/user
    relation manager: auth/user
    permission read = viewer + comment
    permission comment = commenter + write
    permission write = editor + manage
    permission manage = manager
}
definition probe/parent {
    relation middle: probe/middle // rebac:field=parent
    relation private: probe/parent // rebac:const={"target_id":"private","filters":{"private":true}}
    permission read = (middle->read - private->row_flag) + comment
    permission comment = (middle->comment - private->row_flag) + write
    permission write = middle->write
    permission manage = middle->manage
    permission row_flag = authenticated
}
""",
    )
    assert check_parent_permission_drift([config]) == []

    # Removing the middle type's manage implication must invalidate the proof.
    # A skipped hop (or a duplicate type shadowing it) would still report success.
    source = config.rebac_schema.read_text()
    config.rebac_schema.write_text(source.replace("permission write = editor + manage", "permission write = editor"))
    assert any(error.id == "angee.E056" for error in check_parent_permission_drift([config]))

    if permission in {"read", "comment"}:
        # Direct admission without the private-row exclusion is wider than read.
        config.rebac_schema.write_text(
            source.replace(
                "permission read__direct = nil", "permission read__direct = anchor->unfiltered",
            ).replace(
                "permission row_flag = authenticated",
                f"permission unfiltered = middle->{permission}\n    permission row_flag = authenticated",
            )
        )
        assert any(error.id == "angee.E056" for error in check_parent_permission_drift([config]))


@pytest.mark.parametrize("permission, inherited", [("read", "comment"), ("read", "write"), ("comment", "write")])
def test_e056_proves_parent_permissions_with_shared_exclusions(parent_access_check_model, permission, inherited):
    _, config = parent_access_check_model(
        f"anchor->{permission} + anchor->{inherited}",
        parent=permission,
        parent_schema="""
definition probe/parent {
    relation viewer: auth/user
    relation commenter: auth/user
    relation editor: auth/user
    relation manager: auth/user
    relation trashed: auth/user
    permission read = ((viewer + comment) - trashed) + manage
    permission comment = ((commenter + write) - trashed) + manage
    permission write = (editor - trashed) + manage
    permission manage = manager
}
""",
    )
    assert check_parent_permission_drift([config]) == []


@pytest.mark.parametrize(
    "write",
    ["editor + manager", "(editor - other) + manager"],
    ids=["missing-exclusion", "different-exclusion"],
)
def test_e056_refuses_parent_permissions_with_different_exclusions(parent_access_check_model, write):
    _, config = parent_access_check_model(
        "anchor->read + anchor->write",
        parent="read",
        parent_schema=f"""
definition probe/parent {{
    relation viewer: auth/user
    relation editor: auth/user
    relation manager: auth/user
    relation trashed: auth/user
    relation other: auth/user
    permission read = ((viewer + write) - trashed) + manager
    permission write = {write}
}}
""",
    )
    [error] = check_parent_permission_drift([config])
    assert error.id == "angee.E056"
    assert "is narrower than the policy; missing arms" in error.msg and "anchor->write" in error.msg


def test_e056_refuses_unproved_recursive_parent_implication(parent_access_check_model):
    _, config = parent_access_check_model(
        "anchor->read + anchor->write",
        parent="read",
        parent_schema="""
definition probe/parent {
    relation parent: probe/parent // rebac:field=parent
    relation writer: auth/user
    permission read = parent->read
    permission write = parent->write + writer
}
""",
    )
    [error] = check_parent_permission_drift([config])
    assert error.id == "angee.E056"
    assert "is narrower than the policy; missing arms" in error.msg and "anchor->write" in error.msg


@pytest.mark.parametrize(
    "expression, options, problem",
    [
        ("anchor->write + (local & anchor->write)", {}, None),
        ("anchor->read + (local & anchor->write)", {"parent": "read"}, None),
        ("anchor->write + (local & anchor->read)", {}, "cannot cover these intersection/exclusion expressions"),
        ("anchor->write + (local & anchor->read)", {"conditional": ("read", "local")}, None),
        ("anchor->write + (anchor->read & local)", {"conditional": ("read", "local")}, None),
        ("anchor->write + (other & anchor->read)", {"conditional": ("read", "local")}, "extra conditional arms"),
        (
            "anchor->write + (local & anchor->read)",
            {
                "conditional": ("read", "local"),
                "backing": '{"path":"parent","filters":{"enabled":true}}',
            },
            "filtered parent relation",
        ),
        ("anchor->write + (local & other)", {"direct": "local & other"}, None),
        ("anchor->write - local", {}, "extra parent arms"),
        ("anchor->write + read__alias", {"direct": "other + local + nil"}, None),
        ("anchor->write + read__alias", {"alias": "read"}, "recursive permission probe/child#read"),
        ("anchor->write + parent__unbacked->write", {}, "is narrower than the policy; missing arms"),
        ("local & anchor->read", {"parent": None, "direct_name": None, "conditional": ("read", "local")}, None),
        (
            "other & anchor->read",
            {"parent": None, "direct_name": None, "conditional": ("read", "local")},
            "extra conditional arms",
        ),
        ("anchor->write + local", {"direct_name": "local"}, None),
        ("local", {"parent": None, "direct": "local"}, None),
        ("local", {"direct": "local"}, "could not prove parent admission is within the policy; extra parent arms"),
        ("local & anchor->write", {}, "could not prove parent admission is within the policy; extra parent arms"),
        ("anchor->write", {"backing": '{"path":"parent","filters":{"enabled":true}}'}, "filtered parent relation"),
        ("anchor->write + anchor->read", {}, "is narrower than the policy; missing arms"),
        (
            "anchor->write",
            {"conditional": ("read", "local")},
            "could not prove conditional admission is within the policy; extra conditional arms",
        ),
        (
            "anchor->write",
            {"extra_relations": "relation second: probe/other_parent // rebac:field=parent"},
            "second->write",
        ),
        ("anchor->read + (local - other)", {"parent": "read", "direct": "local - other"}, None),
        ("anchor->write + (other & local)", {"direct": "other & local"}, None),
        (
            "anchor->write + (local & anchor->read)",
            {
                "conditional": ("read", "read__alias"),
                "alias": "local",
            },
            None,
        ),
    ],
    ids=[
        "parent-intersection",
        "stricter-parent-permission",
        "wider-parent-permission",
        "conditional",
        "reversed-conditional",
        "wrong-conditional-relation",
        "filtered-conditional",
        "native-direct-intersection",
        "exclusion",
        "aliases-and-nil",
        "cyclic-alias",
        "unbacked-parent-prefix",
        "conditional-only",
        "conditional-only-drift",
        "direct-relation",
        "direct-only",
        "missing-parent",
        "intersection-without-parent",
        "filtered-parent",
        "broader-parent-arrow",
        "missing-conditional",
        "missing-second-parent",
        "native-direct-exclusion",
        "reversed-native-direct-intersection",
        "conditional-alias",
    ],
)
def test_e056_proves_compound_arms(parent_access_check_model, expression, options, problem):
    model, config = parent_access_check_model(expression, **options)
    errors = check_parent_permission_drift([config])
    if problem is None:
        assert errors == []
    else:
        assert errors and all(error.id == "angee.E056" and error.obj is model for error in errors)
        assert all("probe/child#read" in error.msg for error in errors)
        assert any(problem in error.msg for error in errors), "\n".join(str(error) for error in errors)
        if "parent__unbacked" in expression:
            assert any("parent__unbacked->write" in error.msg for error in errors)


@pytest.mark.parametrize("guard", ["native", "classmethod", "staticmethod", "overridden-proof"])
def test_e056_skips_only_guarded_bounded_models(parent_access_check_model, monkeypatch, guard):
    model, config = parent_access_check_model("anchor->write + other", direct_name=None)
    model.parent_bounded_only = True
    effective = parse_zed("definition probe/child { permission read = authenticated }")
    monkeypatch.setattr(permissions, "backend", lambda: SimpleNamespace(schema=lambda: effective))
    assert model.uses_parent_permission("read", bounded=True) is False
    if guard == "classmethod":
        model.uses_parent_permission = classmethod(lambda cls, permission, *, bounded=False: True)
    elif guard == "staticmethod":
        model.uses_parent_permission = staticmethod(lambda permission, *, bounded=False: True)
    elif guard == "overridden-proof":
        model.bounded_parent_permission_matches = classmethod(lambda cls, parent, permission: True)
    errors = check_parent_permission_drift([config])
    assert bool(errors) is (guard != "native")
    assert all(error.id == "angee.E056" and error.obj is model for error in errors)


@isolate_apps()
def test_requests_use_synced_policy_without_reading_artifacts(monkeypatch):
    class Record(models.Model, metaclass=RebacModelBase):
        secret = models.CharField(max_length=30)
        class Meta:
            abstract = True
            app_label = 'policy_probe'
            rebac_resource_type = 'probe/record'

    schema = parse_zed(
        'definition probe/record {\npermission read = anonymous\npermission read__secret = anonymous\n}'
    )
    monkeypatch.setattr('angee.base.permissions.backend', lambda: SimpleNamespace(schema=lambda: schema))
    def forbid_read(*args, **kwargs):
        raise AssertionError('request read permission artifacts')
    monkeypatch.setattr(Path, 'read_text', forbid_read)
    assert effective_rebac_definition(Record) is schema.get_definition('probe/record')
    assert is_gated_read_axis(Record, 'secret')
    declared = parse_zed('definition probe/record { permission read = anonymous }')
    assert not is_gated_read_axis(
        Record, 'secret', definition_for=lambda model: declared.get_definition('probe/record'),
    )


def test_startup_snapshot_needs_no_policy_backend(tmp_path, monkeypatch):
    path = tmp_path / 'permissions.zed'
    path.write_text('definition probe/record { permission read = anonymous }')
    config = SimpleNamespace(path=str(tmp_path), rebac_schema=str(path))
    def forbid_backend():
        raise AssertionError('startup queried policy backend')
    monkeypatch.setattr('angee.base.permissions.backend', forbid_backend)
    assert declared_rebac_schema(config).get_definition('probe/record') is not None


def test_schema_binding_retains_source_and_honors_a_new_authored_override(tmp_path):
    class ProbeConfig(AppConfig):
        name = "probe"
        path = str(tmp_path)

    config = ProbeConfig("probe", ModuleType("probe"))
    source = tmp_path / "permissions.zed"
    source.write_text("definition probe/source {}")
    generated = tmp_path / "compiled.zed"
    generated.write_text("definition probe/compiled {}")
    override = tmp_path / "override.zed"
    override.write_text("definition probe/override {}")
    assert declared_schema_path(config) == source
    bind_rebac_schema(config, generated)
    assert declared_schema_path(config) == source
    assert declared_rebac_schema(config).get_definition("probe/compiled") is not None
    setattr(config, "rebac_schema", override)
    overridden = declared_rebac_schema(config)
    assert overridden.get_definition("probe/override") is not None
    assert declared_rebac_schema(config) is overridden
    assert declared_schema_path(config) == override
    bind_rebac_schema(config, generated)
    assert declared_schema_path(config) == override
    assert declared_rebac_schema(config).get_definition("probe/compiled") is not None
    bind_rebac_schema(config, None)
    assert declared_rebac_schema(config).get_definition("probe/override") is not None


def test_field_declarations_reuse_one_native_parse_and_file_read(tmp_path, monkeypatch):
    from tests.scopedemo.models import Scope

    config = permissions.apps.get_app_config(Scope._meta.app_label)
    path = tmp_path / "effective.zed"
    path.write_text("definition scopedemo/scope { permission read = anonymous }")
    monkeypatch.setattr(config, "rebac_schema", path, raising=False)
    parsed = []
    reads = []
    native_parse = permissions.parse_zed
    native_read = Path.read_text

    def parse(text):
        parsed.append(text)
        return native_parse(text)

    def read(source, *args, **kwargs):
        if source == path:
            reads.append(source)
        return native_read(source, *args, **kwargs)

    monkeypatch.setattr(permissions, "parse_zed", parse)
    monkeypatch.setattr(Path, "read_text", read)
    first = declared_rebac_definition(Scope)
    assert first is not None
    for _ in range(30):
        assert declared_rebac_definition(Scope) is first
    assert len(parsed) == len(reads) == 1


@pytest.mark.parametrize("atomic", [False, True])
def test_bound_schema_invalidates_equal_size_rewrites_with_restored_mtime(tmp_path, atomic):
    path = tmp_path / "permissions.zed"
    path.write_text("definition probe/record { permission read = anonymous }")
    config = SimpleNamespace(path=str(tmp_path), rebac_schema=path)
    first = declared_rebac_schema(config)
    status = path.stat()
    replacement = path.with_suffix(".new") if atomic else path
    replacement.write_text("definition probe/record { permission edit = anonymous }")
    os.utime(replacement, ns=(status.st_atime_ns, status.st_mtime_ns))
    if atomic:
        replacement.replace(path)
    assert path.stat().st_size == status.st_size
    assert path.stat().st_mtime_ns == status.st_mtime_ns
    second = declared_rebac_schema(config)
    assert second is not first
    assert [permission.name for permission in second.get_definition("probe/record").permissions] == ["edit"]


def test_missing_bound_schema_drops_its_parse_and_observes_restoration(tmp_path):
    path = tmp_path / "permissions.zed"
    text = "definition probe/record { permission read = anonymous }"
    path.write_text(text)
    config = SimpleNamespace(path=str(tmp_path), rebac_schema=path)
    first = declared_rebac_schema(config)
    path.unlink()
    assert declared_rebac_schema(config) is None
    path.write_text(text)
    restored = declared_rebac_schema(config)
    assert restored is not first and restored.get_definition("probe/record") is not None


def test_explicit_schema_rebinding_releases_the_held_parse(tmp_path):
    path = tmp_path / "permissions.zed"
    path.write_text("definition probe/record { permission read = anonymous }")
    config = SimpleNamespace(path=str(tmp_path), rebac_schema=path)
    first = declared_rebac_schema(config)
    bind_rebac_schema(config, path)
    second = declared_rebac_schema(config)
    assert second is not first
    assert declared_rebac_schema(config) is second


def test_a_unit_of_work_keeps_its_callers_evaluator_scope_and_opens_one_without():
    @ensure_evaluator_scope()
    def work():
        return current_evaluator()

    assert current_evaluator() is None
    with ensure_evaluator_scope():
        opened = current_evaluator()
        assert opened is not None and work() is opened
    assert current_evaluator() is None
    with evaluator_scope() as held:
        assert work() is held
        # An empty context drops the caller's scope with everything else ambient; the work opens its own.
        isolated = Context().run(work)
        assert isolated is not None and isolated is not held
    first, second = work(), work()
    assert first is not None and second is not None and first is not second
