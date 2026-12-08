"""Reference-policy equivalence and bounded production SQL for records with parent access.

Run on the composed extraction host with projects, posts and tags installed.
The company-role seat uses IAM's native group subject set, the same public
contract consumer company roles contribute; no company model lives in Angee.
"""

from __future__ import annotations

import json
from copy import copy
from dataclasses import replace
from pathlib import Path

import pytest
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import EmptyResultSet, ValidationError
from django.db import connection, models
from django.test.utils import CaptureQueriesContext
from rebac import PermissionDenied, actor_context, generic_target, system_context, to_subject_ref
from rebac.backends import backend
from rebac.resources import model_resource_type

from angee.base.models.parent_access import ParentAccessMixin
from angee.base.querysets import query_batch_size
from angee.base.serialization import canonical_json_sha256
from angee.base.testing.permissions import grant_test_relation
from angee.extraction.acquisition import PageCarrier
from angee.extraction.testing.fixtures import evidence as evidence
from angee.graphql.capabilities import held_permissions, permission_annotations
from angee.iam.testing import create_user
from angee.projects.testing.fixtures import activity_catalog as activity_catalog
from angee.storage.testing import PNG_BYTES
from angee.storage.testing import drive as drive
from angee.storage.testing import image_drive as image_drive

pytest_plugins = ["angee.provenance.testing.fixtures"]

FAMILIES = {
    "storage": ("File",),
    "messaging": (
        "Thread",
        "Message",
        "Part",
        "Recipient",
        "Reaction",
        "MessageEdge",
        "ThreadFollower",
        "ThreadAttachment",
    ),
    "extraction": ("Extraction", "ExtractionSource", "ExtractionPage", "ExtractionPart"),
    "projects": ("Activity",),
    "tags": ("TagAssignment",),
    "posts": ("PostMetrics",),
}

VERBS = frozenset(("read", "comment", "write", "manage", "create", "delete", "share"))


@pytest.fixture
def parents(evidence, activity_catalog):
    retain, evidence_values = evidence
    owner = evidence_values["actor"]
    seats = {
        name: create_user(f"parent-{name}", audience="guest" if name in {"guest", "viewer", "nobody"} else "member")
        for name in ("member", "company_role", "guest", "viewer", "nobody")
    }
    seats["owner"] = owner
    get = apps.get_model
    with system_context(reason="fixtures.load"):
        group = get("iam", "Group").objects.create(name="Company reviewers")
        grant_test_relation(group, "member", seats["company_role"])
        parents = [
            get("projects", name).objects.create(title=f"Parent {name}", owner=owner) for name in ("Project", "Task")
        ]
        for role, seat in (("viewer", seats["member"]), ("viewer", seats["guest"]), ("viewer", group)):
            grant_test_relation(parents[0], role, seat)
        grant_test_relation(parents[1], "viewer", seats["viewer"])
        handle = get("parties", "Handle").objects.create(platform="email", value="parent@example.test")
        party = get("parties", "Party").objects.for_user(owner)
        tag = get("tags", "Tag").objects.create(name="Parent evidence")
        for parent in parents:
            thread_model = get("messaging", "Thread")
            thread = thread_model.objects.create(**generic_target(parent).lookups(thread_model, "parent"))
            message = get("messaging", "Message").objects.create(thread=thread)
            other = get("messaging", "Message").objects.create(thread=thread)
            get("messaging", "Part").objects.create(message=message, type="text/plain")
            get("messaging", "Recipient").objects.create(message=message, handle=handle)
            get("messaging", "Reaction").objects.create(message=message, handle=handle, reaction="ok")
            get("messaging", "MessageEdge").objects.create(src=message, dst=other)
            get("messaging", "ThreadFollower").objects.create(thread=thread, party=party)
            attachment = get("messaging", "ThreadAttachment")
            attachment.objects.create(
                thread=thread,
                role="source",
                **generic_target(parent).lookups(attachment, "target"),
            )
            get("posts", "PostMetrics").objects.create(message=message)
            assignment = get("tags", "TagAssignment")
            assignment.objects.create(tag=tag, **generic_target(parent).lookups(assignment, "target"))
            get("projects", "Activity").objects.schedule(
                parent,
                title="Review",
                assignee=seats["member"] if parent == parents[0] else owner,
            )
    for parent in parents:
        occurrence = evidence_values["target"].with_actor(owner).occurrence(parent)
        sources = (replace(evidence_values["sources"][0], file=occurrence),)
        retained = retain(
            target=occurrence,
            sources=sources,
            pages=(PageCarrier(source_position=0, page_position=0, width=10, height=10, dpi=72),),
        )
        revised = retain(target=occurrence, sources=sources, base=retained, request_key="revision")
        for revision in (retained, revised):
            assert revision.parent == parent
            for related in (revision.sources, revision.parts, revision.pages):
                assert related.for_parent(parent, actor=owner).exists()
    with system_context(reason="fixtures.load"):
        grant_test_relation(evidence_values["target"], "viewer", seats["viewer"])
        personal = get("messaging", "Thread").objects.create(owner=owner)
        grant_test_relation(personal, "viewer", seats["viewer"])
        get("messaging", "Message").objects.create(thread=personal)
    return seats, parents


@pytest.fixture
def point_parents(parents, image_drive, evidence):
    """Exercise inherited, conditional, direct and signed-in-only parent access."""
    seats, parents = parents
    seats = {
        **seats,
        "writer": create_user("parent-writer"),
        "stranger": create_user("parent-stranger"),
        "anonymous": AnonymousUser(),
    }
    get = apps.get_model
    retain, values = evidence
    returned = []
    with actor_context(seats["stranger"]), system_context(reason="fixtures.load"):
        agent = get("agents", "Agent").objects.create(name="Parent agent", owner=seats["owner"])
        seats["agent"] = agent.principal_subject()
        for parent in parents:
            grant_test_relation(parent, "editor", seats["writer"])
        grant_test_relation(values["target"], "editor", seats["agent"])
        personal = get("messaging", "Thread")._base_manager.get(parent_object_id=None, owner=seats["owner"])
        grant_test_relation(personal, "editor", seats["agent"])
        returned.append(get("storage", "File").objects.ingest_image(PNG_BYTES))
        drive = get("storage", "Drive").objects.create(
            backend=image_drive.backend,
            slug="signed-in-parent",
            name="Signed-in parent",
            prefix="signed-in",
            owner=seats["owner"],
            owns_items=True,
            visibility="signed_in",
        )
        grant_test_relation(drive, "viewer", seats["member"])
        grant_test_relation(drive, "editor", seats["writer"])
        folder = get("storage", "Folder").objects.create(drive=drive, name="Signed-in folder")
        for parent in (drive, folder):
            file, _created = get("storage", "File").objects.ingest_bytes(
                values["sources"][0].content,
                filename="signed-in.txt",
                drive_id=str(drive.sqid),
                folder_id=str(folder.sqid) if parent == folder else "",
            )
            returned.append(file)
            assignment = get("tags", "TagAssignment")
            assignment.objects.create(
                tag=get("tags", "Tag")._base_manager.get(name="Parent evidence"),
                **generic_target(file).lookups(assignment, "target"),
            )
    for file in returned[1:]:
        source = copy(file).with_actor(seats["owner"])
        retain(
            target=source,
            sources=(replace(values["sources"][0], file=source),),
            pages=(PageCarrier(source_position=0, page_position=0, width=10, height=10, dpi=72),),
        )
    return seats, returned


def test_every_parent_access_model_point_check_equals_its_scope(point_parents):
    """Every installed model with parent access and declared verb uses the same row authority."""
    seats, returned = point_parents
    models_by_label = {
        model._meta.label_lower: model for model in apps.get_models() if issubclass(model, ParentAccessMixin)
    }
    assert set(models_by_label) == {
        apps.get_model(app, name)._meta.label_lower for app, names in FAMILIES.items() for name in names
    }, "Extend the fixtures when another framework model becomes parent_access."
    disagreements = []
    for label, model in sorted(models_by_label.items()):
        definition = backend().schema().get_definition(model_resource_type(model))
        actions = sorted(permission.name for permission in definition.permissions if permission.name in VERBS)
        assert actions, label
        rows = list(model._base_manager.order_by("pk"))
        assert rows, (label, "Every model with parent access needs persisted witnesses.")
        for seat, actor in seats.items():
            with actor_context(actor):
                for action in actions:
                    expected = set(model.objects.with_action(action).values_list("pk", flat=True))
                    reference = backend().queryset_filter(
                        model=model,
                        subject=to_subject_ref(actor),
                        action=action,
                        using="default",
                    )
                    assert expected == set(model._base_manager.filter(reference).values_list("pk", flat=True)), (
                        label,
                        seat,
                        action,
                        "The full Zed policy remains the scope oracle.",
                    )
                    if seat == "owner":
                        assert expected, (label, action, "Missing positive witness.")
                    if seat == "anonymous":
                        assert not expected, (label, action, "Anonymous must be denied.")
                    for row in rows:
                        scoped = model.objects.with_action(action).filter(pk=row.pk).exists()
                        if scoped != (row.pk in expected):
                            disagreements.append((label, seat, action, row.pk, "bounded scope", scoped))
                        allowed = row.with_actor(actor).has_access(action)
                        try:
                            row.require_access(action)
                        except PermissionDenied:
                            required = False
                        else:
                            required = True
                        if (allowed, required) != (scoped, scoped):
                            disagreements.append((label, seat, action, row.pk, scoped, allowed, required))
    # Do not bind these factory results: doing so clears a leaked sudo flag.
    with actor_context(seats["stranger"]):
        for row in returned:
            for action in sorted(VERBS):
                scoped = type(row).objects.with_action(action).filter(pk=row.pk).exists()
                assert scoped == (action == "read"), (row.parent, action, "Signed-in visibility grants only read.")
                allowed = row.has_access(action)
                try:
                    row.require_access(action)
                except PermissionDenied:
                    required = False
                else:
                    required = True
                if (allowed, required) != (scoped, scoped):
                    disagreements.append((row._meta.label, "factory result", action, scoped, allowed, required))
    assert not disagreements, disagreements


@pytest.fixture
def reference_only():
    """Native policy is the oracle for both bounded proofs and ordinary scoped queries."""
    return backend().queryset_filter


@pytest.mark.parametrize("family", FAMILIES)
def test_parent_family_equals_full_policy(parents, reference_only, family):
    seats, _parents = parents
    for name in FAMILIES[family]:
        model = apps.get_model(family, name)
        for seat, actor in seats.items():
            union = reference_only(model=model, subject=to_subject_ref(actor), action="read", using="default")
            expected = set(model._base_manager.filter(union).values_list("pk", flat=True))
            if seat in {"owner", "member", "company_role", "guest", "viewer"}:
                assert expected, (model, seat, "fixture must exercise an admitted parent")
            else:
                assert not expected, (model, seat)
            actual = model.objects.through_parent(actor=actor)
            assert set(actual.values_list("pk", flat=True)) == expected, (model, seat)
            assert {row.pk for row in actual} == expected, (model, seat)
            automatic = model.objects.with_actor(actor)
            assert set(automatic.values_list("pk", flat=True)) == expected
            assert {row.pk for row in automatic.iterator()} == expected
            assert automatic.count() == len(expected)
            assert automatic.exists() == bool(expected)
            assert automatic.aggregate(total=models.Count("pk"))["total"] == len(expected)
            nested = model._base_manager.filter(pk__in=model.objects.with_actor(actor).values("pk"))
            assert set(nested.values_list("pk", flat=True)) == expected
            with actor_context(actor):
                assert {row.pk for row in model.objects.all()} == expected
            for row in model._base_manager.all():
                assert row.with_actor(actor).has_access("read") == (row.pk in expected), (model, seat, row.pk)


def test_parent_actor_and_read_scope_cannot_authorize_writes(parents, reference_only):
    seats, parents = parents
    model = apps.get_model("messaging", "Message")
    assert query_batch_size(model.objects.with_actor(seats["member"])) > 0
    with actor_context(seats["nobody"]):
        rows = model.objects.with_actor(seats["member"]).through_parent()
        assert rows.exists()
        assert not rows.with_actor(seats["nobody"]).through_parent().exists()
        assert list(model.objects.for_parent(parents[0], actor=seats["member"]))
    with pytest.raises(PermissionDenied, match="Parent read admission"):
        rows.update(metadata={})
    row = rows.first()
    assert row.actor() == to_subject_ref(seats["member"])
    assert not row.is_sudo()
    with pytest.raises(PermissionDenied):
        row.require_access("write")


@pytest.mark.parametrize("multiple_parents", [False, True])
def test_native_parent_admission_is_lazy_and_delivery_keeps_locks(parents, monkeypatch, multiple_parents):
    """Compile lock SQL on SQLite too; constructing admission never reads candidate rows."""
    seats, parents = parents
    model = apps.get_model("extraction", "Extraction")
    rows = model.objects.with_actor(seats["owner"])
    if not multiple_parents:
        rows = rows.filter(**model.parent_lookups(parents[0]))
    locked = rows.lock_if_supported()
    monkeypatch.setattr(connection.features, "has_select_for_update", True)
    monkeypatch.setattr(connection.features, "has_select_for_update_of", True)
    with CaptureQueriesContext(connection) as queries:
        admitted = locked.through_parent()
    discovery = [query["sql"] for query in queries if query["sql"].startswith("SELECT DISTINCT")]
    assert discovery == []
    assert all(not ("DISTINCT" in query["sql"] and "FOR UPDATE" in query["sql"]) for query in queries)
    assert locked.query.select_for_update and admitted.query.select_for_update
    sql, _params = admitted.query.get_compiler(using=admitted.db).as_sql()
    assert f'FOR UPDATE OF "{model._meta.db_table}"' in sql


def test_require_access_system_precedes_ambient_but_not_explicit_actor(parents):
    seats, parents = parents
    parent = type(parents[0])._base_manager.get(pk=parents[0].pk)
    with actor_context(seats["nobody"]), system_context(reason="fixtures.load"):
        parent.require_access("write")
        with pytest.raises(PermissionDenied):
            parent.require_access("write", seats["nobody"])


def test_permission_projections_and_related_managers_use_parents(parents, reference_only):
    seats, parents = parents
    for actor in (seats["owner"], seats["member"], seats["nobody"]):
        with actor_context(actor):
            for app, names in FAMILIES.items():
                model = apps.get_model(app, names[0])
                annotations = permission_annotations(model, ("read", "write"))
                rows = model.objects.annotate(**annotations)
                for row in rows:
                    assert annotations.keys() <= vars(row).keys()
                    with CaptureQueriesContext(connection) as queries:
                        held = held_permissions(row, ("read", "write"))
                    assert not queries, "Permission projections must reuse the batch's annotations."
                    assert "read" in held
                    assert ("write" in held) == row.has_access("write")
            parent = type(parents[0])._base_manager.get(pk=parents[0].pk).with_actor(actor)
            assert parent.tag_assignments.exists() == (actor != seats["nobody"])


def sql_size(rows):
    try:
        return len(rows.query.get_compiler(using="default").as_sql()[0])
    except EmptyResultSet:
        return 0


@pytest.mark.parametrize("attachments", [1, 3])
def test_message_attachment_digest_inputs_need_at_most_eight_statements(parents, evidence, attachments):
    seats, roots = parents
    _, values = evidence
    Message = apps.get_model("messaging", "Message")
    Part = apps.get_model("messaging", "Part")
    File = apps.get_model("storage", "File")
    visible = []
    with actor_context(seats["owner"]):
        for index in range(attachments):
            source, _ = File.objects.ingest_bytes(
                f"Attachment {index}".encode(), filename=f"attachment-{index}.txt",
                drive_id=str(values["target"].drive.sqid),
            )
            visible.append(source.occurrence(roots[0]))
    with system_context(reason="fixtures.load"):
        thread = apps.get_model("messaging", "Thread").objects.create(parent=roots[0])
        message = Message.objects.create(thread=thread)
        for index, file in enumerate(visible):
            Part.objects.create(message=message, position=index, file=file, type="text/plain")

    def inputs():
        message.require_access("read", actor=seats["member"])
        messages = list(Message.objects.filter(pk=message.pk).values_list("pk", "thread_id", "metadata"))
        parts = list(Part.objects.filter(message=message).order_by("position").values_list("pk", "file_id", "type"))
        files = list(File.objects.filter(pk__in=[part[1] for part in parts]).order_by("pk")
                     .values_list("pk", "blob__content_hash"))
        if {part[1] for part in parts} - {file[0] for file in files}:
            raise PermissionDenied("The digest requires every attached file to be readable.")
        return messages, parts, files

    with system_context(reason="tests.digest.expected"):
        expected = inputs()
    with actor_context(seats["member"]):
        inputs()  # Warm schema metadata; no persistent permission proof is retained.
        with CaptureQueriesContext(connection) as queries:
            actual = inputs()
        assert len(queries) <= 8, "\n".join(query["sql"][:180] for query in queries)
        assert actual == expected
        assert canonical_json_sha256(actual) == canonical_json_sha256(expected)
    # A readable part does not lend read permission to a hidden or trashed file.
    hidden = values["target"].with_actor(seats["owner"]).occurrence(roots[1])
    with system_context(reason="fixtures.load"), pytest.raises(ValidationError, match="must belong"):
        Part.objects.create(message=message, position=attachments, file=hidden, type="text/plain")
    with actor_context(seats["member"]):
        candidates = [hidden.pk, *(file.pk for file in visible)]
        assert set(File.objects.filter(pk__in=candidates).values_list("pk", flat=True)) == {
            file.pk for file in visible
        }
        assert {pk for pk, _ in inputs()[2]} == {file.pk for file in visible}
    visible[0].with_actor(seats["owner"]).trash()
    with actor_context(seats["member"]), pytest.raises(PermissionDenied, match="every attached file"):
        inputs()


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Six engine-compiled production queries exceed 120,000 SQL characters; "
        "requires an upstream REBAC compiler change."
    ),
)
def test_production_read_width_budget(parents, reference_only):
    """Production reads, bounded and unbounded, stay within the SQL width budget."""
    seats, roots = parents
    actor = seats["member"]
    sizes = {}
    guarded = {}
    for model in apps.get_models():
        resource_type = model_resource_type(model)
        if not resource_type:
            continue
        production = model._default_manager.all().through_parent(actor=actor)
        after = sql_size(production)
        if issubclass(model, ParentAccessMixin):
            union = reference_only(model=model, subject=to_subject_ref(actor), action="read", using="default")
            with system_context(reason="tests.parent.reference"):
                native = sql_size(model._default_manager.filter(union))
            assert after == native, (resource_type, after, native)
            sizes[resource_type] = {"native": native, "production": after}
            widths = [
                sql_size(model.objects.for_parents(type(parent), [parent.pk], actor=actor))
                for parent in roots
            ]
            sizes[resource_type]["bounded"] = max(widths)
        guarded[resource_type] = after
    assert len(sizes) == 16
    output = Path(__file__).resolve().parents[4] / ".test-hosts/parent"
    output.mkdir(parents=True, exist_ok=True)
    (output / "widths.json").write_text(json.dumps(sizes, indent=2, sort_keys=True) + "\n")
    (output / "guarded-widths.json").write_text(json.dumps(guarded, indent=2, sort_keys=True) + "\n")
    assert {name: width for name, width in guarded.items() if width > 120_000} == {}
    assert {name: widths["bounded"] for name, widths in sizes.items() if widths["bounded"] > 120_000} == {}
