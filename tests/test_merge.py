"""Record merge: the shared template, its declared reference policies and the shared verb.

Tags exercise shared reference movement and retained identity: assignments
follow the survivor, collisions keep one live edge, and history keeps aliases.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import DO_NOTHING, Q, Subquery
from django.db.models.deletion import ProtectedError
from django.utils import timezone
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from rebac import (
    PermissionDenied,
    RelationshipTuple,
    actor_context,
    generic_target,
    system_context,
    to_object_ref,
    write_relationships,
)
from rebac.actors import to_subject_ref
from rebac.roles import grant as grant_role

from angee.base.checks import check_merge_moves
from angee.base.hooks import resolve_hooks
from angee.base.models import merge as merge_module
from angee.base.models.base import AngeeDataModel
from angee.base.models.identity import public_id_of
from angee.base.models.merge_references import (
    EdgeReference,
    ForeignKeyReference,
    MergePolicy,
    references,
)
from angee.base.models.refs import RecordRefMixin
from angee.graphql import records
from angee.graphql.testing.documents import execute_schema, result_data
from angee.messaging.testing.models import Directory, Handle, Message, Party, Reaction, Recipient
from angee.projects.testing.models import Link, Project, Queue, Task
from angee.provenance import checks as provenance_checks
from angee.provenance.context import changeset
from angee.provenance.contrib.angee.history import ModelHistory
from angee.provenance.querysets import model_history
from angee.provenance.statements import (
    SourceKind,
)
from angee.resources.testing.models import Resource
from angee.spaces.testing.models import Group
from angee.tags import schema as tags_schema
from angee.tags.testing.models import Tag, TagAssignment
from angee.workflows.testing.models import StepWatch, Workflow, WorkflowRun
from tests.conftest import addon_schema, create_user, make_integration
from tests.mtidemo.models import MtiChild, MtiParent
from tests.recordrefdemo.models import (
    CustomColumnEdge,
    MergeReferenceNode,
    SelfLinkedNode,
    TagSlot,
    UniteAccount,
    UniteNode,
    UnitePin,
    UniteSlot,
)
from tests.workflow_steps import document

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def clear_reference_cache() -> Any:
    """Keep class-policy monkeypatches isolated from the installed-reference cache."""

    references.cache_clear()
    yield
    references.cache_clear()


_MERGE = """mutation Merge($type: String!, $id: ID!, $records: [ID!]!) {
  merge_records(target_type: $type, target_id: $id, records: $records, confirm: true) {
    ok message validation_errors
  }
}"""


def _curator(username: str) -> Any:
    """A tag curator: a platform administrator."""

    user = create_user(username)
    with system_context(reason="merge test curator"):
        grant_role(actor=user, role="angee/role:admin")
    return user


def _vocabulary(*, owner: Any = None) -> tuple[Any, Any, Any, Any]:
    """Two tags for one meaning: Ada carries both, Bob only the one to merge away."""

    with system_context(reason="merge test vocabulary"):
        mobile = Tag.objects.create(name="Mobile")
        mobil = Tag.objects.create(name="Mobil")
        ada = Party.objects.create(display_name="Ada", created_by=owner)
        bob = Party.objects.create(display_name="Bob", created_by=owner)
        party_type = ContentType.objects.get_for_model(Party)
        for tag, party in ((mobile, ada), (mobil, ada), (mobil, bob)):
            TagAssignment.objects.create(
                tag=tag,
                content_type=party_type,
                object_id=party.pk,
                **generic_target(party).lookups(TagAssignment, "parent"),
            )
    return mobile, mobil, ada, bob


def _tagged_parties(tag: Any) -> list[Any]:
    with system_context(reason="merge test read"):
        return sorted(TagAssignment._base_manager.filter(tag=tag).values_list("object_id", flat=True))


def test_merging_a_tag_moves_its_assignments_and_collapses_a_duplicate() -> None:
    """Ada keeps one Mobile, Bob gains it, and Mobil remains a historical alias."""

    mobile, mobil, ada, bob = _vocabulary()
    with actor_context(_curator("merge-curator")):
        Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])

    with system_context(reason="merge test read"):
        assert Tag._base_manager.get(pk=mobil.pk).merged_into_id == mobile.pk
        assert TagAssignment.history.filter(tag_id=mobil.pk).exists()
        assert not Tag.objects.canonical().filter(pk=mobil.pk).exists()
        assert TagAssignment._base_manager.filter(tag__in=(mobile, mobil)).count() == 2
    assert _tagged_parties(mobile) == sorted([ada.pk, bob.pk])


def test_several_records_merge_into_one_survivor() -> None:
    mobile, mobil, ada, bob = _vocabulary()
    with system_context(reason="merge test third tag"):
        cell = Tag.objects.create(name="Cell")
    with actor_context(_curator("merge-several")):
        Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil), public_id_of(cell)])

    with system_context(reason="merge test read"):
        assert Tag._base_manager.get(pk=mobil.pk).merged_into_id == mobile.pk
        assert not Tag._base_manager.filter(pk=cell.pk).exists()
    assert _tagged_parties(mobile) == sorted([ada.pk, bob.pk])


def test_a_retained_alias_protects_its_survivor_from_deletion() -> None:
    mobile, mobil, ada, bob = _vocabulary()
    with actor_context(_curator("merge-protected")):
        survivor = Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])
        with pytest.raises(ProtectedError):
            survivor.delete()
        assert Tag.objects.get(pk=mobil.pk).canonical().pk == mobile.pk
    assert _tagged_parties(mobile) == sorted([ada.pk, bob.pk])


@pytest.mark.django_db(transaction=True)
def test_reverting_a_merge_restores_exact_assignment_identities_and_clears_the_alias() -> None:
    curator = _curator("merge-revert")
    mobile, mobil, _ada, _bob = _vocabulary(owner=curator)
    before = set(TagAssignment._base_manager.values_list("pk", "tag_id", "content_type_id", "object_id"))
    with actor_context(curator):
        Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])
        boundary = Tag.history.filter(id=mobil.pk).order_by("-history_id").first().changeset
        changed_assignments = set(
            TagAssignment.history.filter(changeset=boundary).values_list("id", flat=True)
        )
        assert changed_assignments == {pk for pk, tag, _kind, _record in before if tag == mobil.pk}
        reverted = boundary.with_actor(curator).revert()
    assert reverted.activity == "revert"
    assert Tag._base_manager.get(pk=mobil.pk).merged_into_id is None
    assert set(TagAssignment._base_manager.values_list("pk", "tag_id", "content_type_id", "object_id")) == before


@pytest.mark.django_db(transaction=True)
def test_a_second_merge_flattens_aliases_and_revert_restores_the_previous_survivor() -> None:
    curator = _curator("merge-flatten")
    mobile, mobil, ada, bob = _vocabulary(owner=curator)
    with system_context(reason="merge test next survivor"):
        phones = Tag.objects.create(name="Phones")
    with actor_context(curator):
        Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])
        Tag.objects.get(pk=phones.pk).merge(records=[public_id_of(mobile)])
        boundary = Tag.history.filter(id=mobile.pk).order_by("-history_id").first().changeset
        assert Tag._base_manager.get(pk=mobil.pk).merged_into_id == phones.pk
        assert Tag.history.filter(id=mobil.pk, changeset=boundary, merged_into_id=phones.pk).exists()
        assert Tag.objects.get(pk=mobil.pk).canonical().pk == phones.pk
        boundary.with_actor(curator).revert()
        assert Tag.objects.get(pk=mobil.pk).canonical().pk == mobile.pk
    assert Tag._base_manager.get(pk=mobil.pk).merged_into_id == mobile.pk
    assert Tag._base_manager.get(pk=mobile.pk).merged_into_id is None
    assert _tagged_parties(mobile) == sorted([ada.pk, bob.pk])
    assert _tagged_parties(phones) == []


@pytest.mark.django_db(transaction=True)
def test_a_later_survivor_write_refuses_merge_revert_before_edges_move() -> None:
    curator = _curator("merge-revert-later-write")
    mobile, mobil, ada, bob = _vocabulary(owner=curator)
    with actor_context(curator):
        survivor = Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])
        boundary = Tag.history.filter(id=mobil.pk).order_by("-history_id").first().changeset
        assert boundary.pk in survivor.revertable_changesets((boundary,), actor=curator)
        survivor.name = "Mobile phones"
        survivor.save(update_fields=("name",))
        assert boundary.pk not in survivor.revertable_changesets((boundary,), actor=curator)
        with pytest.raises(ValidationError) as refusal:
            boundary.with_actor(curator).revert()
        assert refusal.value.code == "later_change"
    assert Tag._base_manager.get(pk=mobil.pk).merged_into_id == mobile.pk
    assert _tagged_parties(mobile) == sorted([ada.pk, bob.pk])


@pytest.mark.django_db(transaction=True)
def test_a_merge_whose_survivor_is_gone_is_not_refused_for_what_its_survivor_recorded(settings: Any) -> None:
    """Only a standing survivor's history speaks for an unchanged survivor; a deleted one's later rows do not."""
    curator = _curator("merge-revert-survivor-gone")
    mobile, mobil, _ada, _bob = _vocabulary(owner=curator)
    with actor_context(curator):
        Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])
    boundary = Tag.history.filter(id=mobil.pk).order_by("-history_id").first().changeset
    history = model_history(Tag)
    assert isinstance(history, ModelHistory)
    assert not Tag.history.filter(id=mobile.pk, changeset=boundary).exists()
    with system_context(reason="merge test survivor write"), changeset(fresh=True, change_reason="Survivor write"):
        Tag._base_manager.filter(pk=mobile.pk).update(name="Mobile phones")
    assert history.revert_blockers(Tag, (boundary,)) == {boundary.pk: "later_change"}

    # Detached and deleted untracked, so the absorbed tag gains no later version of its own.
    settings.SIMPLE_HISTORY_ENABLED = False
    with system_context(reason="merge test survivor removal"):
        Tag._base_manager.filter(pk=mobil.pk).update(merged_into=None)
        Tag._base_manager.filter(pk=mobile.pk).delete()
    settings.SIMPLE_HISTORY_ENABLED = True

    assert history.revert_blockers(Tag, (boundary,)) == {}


def test_merging_needs_write_on_the_survivor() -> None:
    """Someone who may not curate tags merges nothing."""

    mobile, mobil, _ada, _bob = _vocabulary()
    outsider = create_user("merge-outsider")
    with actor_context(outsider), pytest.raises(PermissionDenied, match="kept"):
        Tag._base_manager.get(pk=mobile.pk).with_actor(outsider).merge(records=[public_id_of(mobil)])

    with system_context(reason="merge test read"):
        assert Tag._base_manager.filter(pk__in=(mobile.pk, mobil.pk)).count() == 2


def test_merging_needs_delete_on_each_merged_record(monkeypatch: pytest.MonkeyPatch) -> None:
    mobile, mobil, _ada, _bob = _vocabulary()
    allowed = Tag.has_access
    monkeypatch.setattr(
        Tag, "has_access", lambda row, action, **kwargs: action != "delete" and allowed(row, action, **kwargs)
    )
    with actor_context(_curator("merge-no-delete")), pytest.raises(PermissionDenied, match="every record"):
        Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])
    assert _tagged_parties(mobil) != []


def test_a_merge_refuses_itself_too_many_and_records_that_are_gone() -> None:
    mobile, _mobil, _ada, _bob = _vocabulary()
    with actor_context(_curator("merge-refusals")):
        survivor = Tag.objects.get(pk=mobile.pk)
        with pytest.raises(ValidationError, match="into itself"):
            survivor.merge(records=[public_id_of(mobile)])
        with pytest.raises(ValidationError, match="no longer exist"):
            survivor.merge(records=["tag_missing"])
        with pytest.raises(ValidationError, match="Choose the records"):
            survivor.merge(records=[])
        with pytest.raises(ValidationError, match="at most 100"):
            survivor.merge(records=["tag_x"] * 101)


def test_a_survivor_referring_to_a_merged_record_refuses_before_anything_moves() -> None:
    """Moving the survivor's own reference would point it at itself, so the fold refuses and nothing moves."""

    with system_context(reason="merge test self reference"):
        merged = MergeReferenceNode.objects.create(title="merged")
        survivor = MergeReferenceNode.objects.create(title="survivor", parent=merged)
        child = MergeReferenceNode.objects.create(title="child", parent=merged)
        with pytest.raises(ValidationError, match="refers to"):
            survivor.fold([merged])
    with system_context(reason="merge test read"):
        assert MergeReferenceNode._base_manager.filter(pk=merged.pk).exists()
        assert set(MergeReferenceNode._base_manager.filter(parent=merged).values_list("pk", flat=True)) == {
            survivor.pk,
            child.pk,
        }


def test_a_record_deleted_while_the_merge_waits_reads_as_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    mobile, mobil, _ada, _bob = _vocabulary()
    resolve = merge_module.instances_from_public_ids

    def resolve_then_lose(*args: Any, **kwargs: Any) -> Any:
        found = resolve(*args, **kwargs)
        with system_context(reason="merge test race"):
            Tag._base_manager.filter(pk=mobil.pk).delete()
        return found

    monkeypatch.setattr(merge_module, "instances_from_public_ids", resolve_then_lose)
    with actor_context(_curator("merge-race")), pytest.raises(ValidationError, match="no longer exist"):
        Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])


def test_an_edge_without_a_merge_policy_blocks_and_its_blockers_project() -> None:
    """An undeclared edge pointing at the merged record refuses the merge, and the projection says so."""

    mobile, mobil, _ada, _bob = _vocabulary()
    CustomColumnEdge.objects.create(target=mobil)
    blocked = {tag.pk for condition, _message in Tag.merge_blockers() for tag in Tag._base_manager.filter(condition)}
    assert blocked == {mobil.pk}
    with actor_context(_curator("merge-blocked")), pytest.raises(ValidationError, match="custom column edges"):
        Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])
    with system_context(reason="merge test read"):
        assert Tag._base_manager.filter(pk=mobil.pk).exists()


def test_a_kept_edge_stays_on_the_merged_record(monkeypatch: pytest.MonkeyPatch) -> None:
    mobile, mobil, _ada, _bob = _vocabulary()
    history = CustomColumnEdge.objects.create(target=mobil)
    monkeypatch.setattr(CustomColumnEdge, "merge_policy", MergePolicy.KEEP)
    with actor_context(_curator("merge-keep")):
        Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])
    with system_context(reason="merge test read"):
        assert CustomColumnEdge.objects.get(pk=history.pk).target_id == str(mobil.pk)


def test_a_clash_outside_the_declared_identity_refuses_rather_than_deletes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rows that only share a unique slot are different facts: the merge stops instead of dropping one."""

    mobile, mobil, _ada, _bob = _vocabulary()
    monkeypatch.setattr(TagAssignment, "merge_identity", ())
    with actor_context(_curator("merge-clash")), pytest.raises(ValidationError, match="same tag"):
        Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])
    with system_context(reason="merge test read"):
        assert TagAssignment._base_manager.filter(tag__in=(mobile, mobil)).count() == 3


def test_references_include_hidden_foreign_keys_and_each_edges_policy() -> None:
    """A delete would collect ``related_name="+"`` rows too, so a merge must see them."""

    party_fields = {
        (ref.model._meta.label, ref.field.name) for ref in references(Party) if isinstance(ref, ForeignKeyReference)
    }
    assert ("messaging.ThreadFollower", "party") in party_fields
    edges = {
        ref.model._meta.label: ref.policy for ref in references(Tag)
        if isinstance(ref, EdgeReference) and issubclass(ref.model, RecordRefMixin)
        and ref.pointer is ref.model.record_ref_field()
    }
    assert edges["tags.TagAssignment"] == MergePolicy.MOVE
    assert edges["workflows.StepWatch"] == MergePolicy.MOVE
    assert edges["workflows.WorkflowRun"] == MergePolicy.KEEP
    assert edges["integrate.RecordLink"] == MergePolicy.MOVE
    # Source links move; the thread contract folds chatter into the survivor's thread.
    assert edges["messaging.ThreadAttachment"] == MergePolicy.MOVE
    assert edges["messaging.Thread"] == MergePolicy.MOVE
    assert edges["projects.Activity"] == MergePolicy.BLOCK


def test_a_generic_pointer_no_edge_declares_blocks() -> None:
    """A plain generic foreign key cannot be moved safely."""

    plain = {ref.model._meta.label: ref.policy for ref in references(Tag) if isinstance(ref, EdgeReference)}
    assert plain["rebac.SchemaOverride"] == MergePolicy.BLOCK


def test_a_record_a_resource_ledger_loaded_refuses_its_merge() -> None:
    """The next load would find no row for the ledger's xref and recreate the merged tag."""

    mobile, mobil, _ada, _bob = _vocabulary()
    with system_context(reason="merge test ledger"):
        Resource.objects.create(
            source_addon="angee.tags",
            source_path="resources/install/tags.yaml",
            tier=Resource.Tier.INSTALL,
            xref="mobil",
            content_hash="sha256:" + "0" * 64,
            target_model=Tag._meta.label,
            target_id=public_id_of(mobil),
        )
    with actor_context(_curator("merge-ledger")), pytest.raises(ValidationError, match="angee.tags resources"):
        Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])
    with system_context(reason="merge test read"):
        assert Tag._base_manager.filter(pk=mobil.pk).exists()


def test_a_share_on_a_multi_table_child_row_is_seen_from_its_parent() -> None:
    """Retiring a parent row deletes its child row, and REBAC cleans the child's shares too."""

    reader = create_user("merge-mti-reader")
    with system_context(reason="merge test mti share"):
        child = MtiChild.objects.create(title="Shared", detail="child")
        parent = MtiParent._base_manager.get(pk=child.pk)
        assert not merge_module.named_in_relationships(parent)
        share = RelationshipTuple(resource=to_object_ref(child), relation="reader", subject=to_subject_ref(reader))
        write_relationships([share])
        assert merge_module.named_in_relationships(parent)


def _links(tag: Any, title: str) -> Any:
    with system_context(reason="merge test link"):
        return Link._base_manager.create(
            parent_content_type=ContentType.objects.get_for_model(Tag),
            parent_object_id=tag.pk,
            url="https://example.test/m",
            title=title,
        )


def test_a_duplicate_that_differs_beyond_its_identity_refuses_unless_its_edge_folds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dropping the merged record's copy of one URL would lose its title; an edge may fold it instead."""

    mobile, mobil, _ada, _bob = _vocabulary()
    _links(mobile, "Kept title")
    _links(mobil, "Merged title")
    with actor_context(_curator("merge-differs")), pytest.raises(ValidationError, match="different details"):
        Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])

    monkeypatch.setattr(Link, "merge_collapse", lambda self, duplicate: True)
    with actor_context(_curator("merge-folds")):
        Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])
    with system_context(reason="merge test read"):
        assert list(Link._base_manager.filter(url="https://example.test/m").values_list(
            "parent_object_id", "title",
        )) == [
            (mobile.pk, "Kept title")
        ]


def test_a_pending_watch_keeps_its_wake_when_its_duplicate_collapses(monkeypatch: pytest.MonkeyPatch) -> None:
    saves: list[Any] = []
    monkeypatch.setattr(StepWatch, "save", lambda self, **kwargs: saves.append(kwargs["update_fields"]))
    kept, duplicate = StepWatch(pending=False), StepWatch(pending=True)
    assert kept.merge_collapse(duplicate)
    assert kept.pending
    assert "pending" in saves[0]


def test_a_history_key_keeps_pointing_at_the_merged_record() -> None:
    """A ``DO_NOTHING`` key is history Django's delete leaves alone; a merge leaves it too."""

    history = [
        ref
        for ref in references(Task)
        if isinstance(ref, ForeignKeyReference) and ref.field.remote_field.on_delete == DO_NOTHING
    ]
    assert history
    assert {ref.policy for ref in history} == {MergePolicy.KEEP}


def test_a_declared_lineage_key_keeps_pointing_at_the_merged_record() -> None:
    """A pointing model's ``merge_policies`` names a key whose policy its ``on_delete`` does not imply."""

    lineage = [
        ref for ref in references(Task)
        if isinstance(ref, ForeignKeyReference) and ref.model is Project and ref.field.name == "converted_from"
    ]
    assert Project.merge_policies == {"converted_from": MergePolicy.KEEP}
    assert [ref.policy for ref in lineage] == [MergePolicy.KEEP]
    assert Project._meta.get_field("converted_from").remote_field.on_delete is not DO_NOTHING


def test_a_key_to_a_multi_table_child_points_and_moves_by_the_shared_key() -> None:
    """``Task.queue`` points at ``Queue``, a child of ``Group``: a group merge reads and moves it by the shared key."""

    owner = create_user("merge-queue-owner")
    with system_context(reason="merge test queues"):
        kept = Queue.objects.create(name="Kept", key="KEPT", slug="kept", owner=owner)
        merged = Queue.objects.create(name="Merged", key="MERGED", slug="merged", owner=owner)
        plain = Group.objects.create(name="Plain", owner=owner, created_by=owner)
        task = Task.objects.create(title="Moves", queue=merged, owner=owner)
        (reference,) = [
            ref
            for ref in references(Group)
            if isinstance(ref, ForeignKeyReference) and ref.model is Task and ref.field.name == "queue"
        ]
        assert list(Group._base_manager.filter(reference.pointing(Group)).values_list("pk", flat=True)) == [merged.pk]
        survivor = Group._base_manager.get(pk=kept.pk)
        reference.move(reference.rows(Group._base_manager.get(pk=merged.pk)), survivor=survivor)
        task.refresh_from_db()
        assert task.queue_id == kept.pk
        with pytest.raises(ValidationError, match="cannot hold"):
            reference.move(reference.rows(survivor), survivor=plain)


def test_a_record_named_in_stored_relationships_is_retained_by_its_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    """A direct share is a stored row the retired record would take with it, so the record stays as a redirect."""

    owner, reader = create_user("merge-share-owner"), create_user("merge-share-reader")
    with system_context(reason="merge test share"):
        project = Project.objects.create(title="Shared", owner=owner)
        assert not merge_module.named_in_relationships(project)
        project.system_grant_record_access("viewer", reader)
        assert merge_module.named_in_relationships(project)

    mobile, mobil, _ada, _bob = _vocabulary()
    monkeypatch.setattr(merge_module, "named_in_relationships", lambda record: record.pk == mobil.pk)
    # A record with evidence (`retained()`) is kept as a redirect instead of deleted,
    # so the stored relationship outlives the merge and nothing refuses it.
    with actor_context(_curator("merge-shared")):
        Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])
    with system_context(reason="merge test read"):
        assert Tag._base_manager.get(pk=mobil.pk).merged_into_id == mobile.pk


def test_a_many_to_many_to_its_own_model_moves_the_links_other_records_hold() -> None:
    """A one-way link from another record follows the merge, collapsing onto one the survivor holds.

    A two-way link mirrors the record's own links, so like them it is the record's data.
    """

    follows, peers = SelfLinkedNode.follows.through, SelfLinkedNode.peers.through
    links = [(ref.model, ref.name, ref.policy) for ref in references(SelfLinkedNode) if ref.model in (follows, peers)]
    assert links == [(follows, "to_selflinkednode", MergePolicy.MOVE)]

    follower, other, merged, kept = (SelfLinkedNode.objects.create() for _ in range(4))
    follower.follows.add(merged, kept)
    other.follows.add(merged)
    merged.follows.add(other)
    reference = next(ref for ref in references(SelfLinkedNode) if ref.model is follows)
    reference.move(reference.rows(merged), survivor=kept)

    assert set(follows.objects.values_list("from_selflinkednode_id", "to_selflinkednode_id")) == {
        (follower.pk, kept.pk),
        (other.pk, kept.pk),
        (merged.pk, other.pk),
    }


def test_a_collision_no_field_set_describes_refuses_the_merge() -> None:
    """A key under an expression constraint moves onto a clash the field sets cannot foresee."""

    mobile, mobil, _ada, _bob = _vocabulary()
    with system_context(reason="merge test tag slots"):
        TagSlot.objects.create(tag=mobile, label="Phone")
        TagSlot.objects.create(tag=mobil, label="phone")
    with actor_context(_curator("merge-expression")), pytest.raises(ValidationError, match="breaks one of their"):
        Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])

    with system_context(reason="merge test read"):
        assert Tag._base_manager.filter(pk=mobil.pk).exists()
    assert _tagged_parties(mobil) != []


def test_a_merge_identity_must_be_a_declared_unique_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """Edges and plain pointing rows reject identity without a declared unique set."""

    monkeypatch.setattr(CustomColumnEdge, "merge_identity", (("target_ct", "target_id"),))
    assert [error.id for error in CustomColumnEdge.check() if error.id == "angee.E037"] == ["angee.E037"]
    monkeypatch.setattr(Reaction, "merge_identity", (("message", "handle"),))
    assert [error.id for error in Reaction.check() if error.id == "angee.E037"] == ["angee.E037"]


def test_a_model_a_revertible_merge_moves_must_keep_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """Revert replays history only, so ``angee.E053`` names a moved model without it, or without the moved column.

    A merge of a model without history (``MergeReferenceNode``) is never revertible and is exempt. Only
    this module's probes are judged: other modules register test models of their own.
    """

    def probes() -> list[Any]:
        errors = provenance_checks.check_merge_history()
        return [error for error in errors if error.obj in (TagSlot, MergeReferenceNode)]

    assert probes() == []
    tracked = provenance_checks.model_history
    monkeypatch.setattr(tracked(TagSlot), "excluded_fields", ["tag"])
    [error] = probes()
    assert (error.id, error.obj) == ("angee.E053", TagSlot)
    assert "excludes tag from history" in error.msg
    monkeypatch.setattr(provenance_checks, "model_history", lambda model: None if model is TagSlot else tracked(model))
    [error] = probes()
    assert error.msg.startswith("recordrefdemo.TagSlot.tag moves in tags.Tag merges but keeps no history")


def test_merge_policies_merge_along_the_class_hierarchy(monkeypatch: pytest.MonkeyPatch) -> None:
    """A model's own policy wins per key without dropping the keys its bases declare."""

    monkeypatch.setattr(AngeeDataModel, "merge_policies", {"handle": MergePolicy.BLOCK, "message": MergePolicy.BLOCK})
    policies = {(ref.model, ref.name): ref.policy for owner in (Handle, Message) for ref in references(owner)}
    assert (policies[Recipient, "handle"], policies[Recipient, "message"]) == (MergePolicy.KEEP, MergePolicy.BLOCK)


def test_a_moved_stance_keeps_its_recency_so_the_tie_break_keeps_its_winner() -> None:
    """Two directories' equal stances on parties that merge: the older stays older, the newer still wins."""

    statements = Party.statements.model
    with system_context(reason="merge test stance recency"):
        owner = create_user("merge-recency")
        # The parties agree on their name, so the merge decides nothing and survivorship alone picks a stance.
        kept, merged = (Party._base_manager.create(display_name="Ada Lovelace", created_by=owner) for _ in range(2))
        older, newer = (
            statements._base_manager.create(
                subject=party,
                aspect="identity",
                display_name=name,
                asserted_by=str(to_subject_ref(make_integration(slug, model=Directory))),
                source_kind=SourceKind.DIRECTORY,
            )
            for party, name, slug in ((merged, "Ada King", "recency-older"), (kept, "Ada Lovelace", "recency-newer"))
        )
        statements._base_manager.filter(pk=older.pk).update(updated_at=timezone.now() - timedelta(days=7))
        older.refresh_from_db()
        newer.refresh_from_db()
        before = (older.updated_at, min((older, newer), key=lambda row: row.sort_key()).pk)

        kept.with_actor(owner).merge(records=[merged.public_id])

        older.refresh_from_db()
        newer.refresh_from_db()
        kept.refresh_from_db()
    assert (older.subject_id, older.superseded_id, newer.superseded_id) == (kept.pk, None, None)
    assert (older.updated_at, min((older, newer), key=lambda row: row.sort_key()).pk) == before
    assert (newer.applied, older.applied, kept.display_name) == (True, False, "Ada Lovelace")


@pytest.mark.django_db(transaction=True)
def test_a_reverted_stance_gets_its_recency_back_so_the_tie_break_returns_to_its_winner() -> None:
    """Reverting a changeset that re-dated a stance restores that stance's recency, not the revert's time."""

    statements = Party.statements.model
    with system_context(reason="revert test stance recency"):
        owner = create_user("revert-recency")
        party = Party._base_manager.create(display_name="Ada Lovelace", created_by=owner)
        older, newer = (
            statements._base_manager.create(
                subject=party,
                aspect="identity",
                display_name=name,
                asserted_by=str(to_subject_ref(make_integration(slug, model=Directory))),
                source_kind=SourceKind.DIRECTORY,
            )
            for name, slug in (("Ada King", "revert-older"), ("Ada Lovelace", "revert-newer"))
        )
        statements._base_manager.filter(pk=older.pk).update(updated_at=timezone.now() - timedelta(days=7))
        older.refresh_from_db()
        newer.refresh_from_db()
        before = (older.display_name, older.updated_at)
        assert min((older, newer), key=lambda row: row.sort_key()).pk == newer.pk

        with changeset(fresh=True, change_reason="test.redate"):
            statements._base_manager.filter(pk=older.pk).update(display_name="Ada K.", updated_at=timezone.now())
        older.refresh_from_db()
        assert min((older, newer), key=lambda row: row.sort_key()).pk == older.pk
        redated = statements.history.filter(id=older.pk).order_by("-history_id").first().changeset

        with changeset(fresh=True, change_reason="test.revert"):
            redated.revert()
        older.refresh_from_db()
    assert (older.display_name, older.updated_at) == before
    assert min((older, newer), key=lambda row: row.sort_key()).pk == newer.pk


@pytest.mark.usefixtures("workflow_step_classes")
def test_a_record_an_unfinished_run_works_on_refuses_its_merge(execution: Any) -> None:
    """Retiring it would cancel the run while the run's watches moved to the record that is kept."""

    actor, _ = execution
    mobile, mobil, ada, bob = _vocabulary()
    workflow = Workflow.objects.install_definition(
        key="merge_guard",
        name="Merge guard",
        draft=document("entry"),
        actor=actor,
    )
    run = WorkflowRun.objects.start(workflow, actor=actor, subject=mobil)
    curator = _curator("merge-run-guard")
    with actor_context(curator), pytest.raises(ValidationError, match="Workflow runs still working on"):
        Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])

    WorkflowRun.objects.cancel(run, actor=actor)
    with actor_context(curator):
        Tag.objects.get(pk=mobile.pk).merge(records=[public_id_of(mobil)])
    assert _tagged_parties(mobile) == sorted([ada.pk, bob.pk])


@pytest.mark.usefixtures("workflow_step_classes")
def test_no_registered_merge_guard_names_the_record_in_its_reason(execution: Any) -> None:
    """A guard's reason reaches the merge dialog and any log of the refusal: it names the record by public id.

    Every guard ``ANGEE_MERGE_GUARDS`` registers on this host is triggered here, on a record whose name is personal
    data; a guard added later fails this test until its refusal is triggered here too, and then meets the same rule.
    """

    actor, _ = execution
    name = "Zephyrine Quillfeather"
    with system_context(reason="merge guard reasons"):
        record = Tag.objects.create(name=name)
    workflow = Workflow.objects.install_definition(
        key="merge_guard_reasons", name="Merge guard reasons", draft=document("entry"), actor=actor,
    )

    def seeded() -> None:
        with system_context(reason="merge guard reasons ledger"):
            Resource.objects.create(
                source_addon="angee.tags", source_path="resources/install/tags.yaml", tier=Resource.Tier.INSTALL,
                xref="zephyrine", content_hash="sha256:" + "0" * 64,
                target_model=Tag._meta.label, target_id=public_id_of(record),
            )

    def working() -> None:
        WorkflowRun.objects.start(workflow, actor=actor, subject=record)

    triggers = {"seeded_record_merge_guard": seeded, "unfinished_run_merge_guard": working}
    guards = resolve_hooks("ANGEE_MERGE_GUARDS")
    assert sorted(guard.__name__ for guard in guards) == sorted(triggers)
    for guard in guards:
        assert guard(record) is None
        triggers[guard.__name__]()
        reason = guard(record)
        assert reason is not None and public_id_of(record) in reason
        assert name not in reason and "Zephyrine" not in reason


def test_the_shared_verb_merges_a_mergeable_type_and_refuses_another() -> None:
    mobile, mobil, ada, bob = _vocabulary()
    curator = _curator("merge-verb")
    schema = addon_schema(tags_schema.schemas, "console", records.schemas)

    refused = execute_schema(
        schema,
        _MERGE,
        {"type": "parties/party", "id": public_id_of(ada), "records": [public_id_of(bob)]},
        user=create_user("merge-verb-stranger"),
    )
    assert result_data(refused)["merge_records"]["ok"] is False

    merged = execute_schema(
        schema,
        _MERGE,
        {"type": "tags/tag", "id": public_id_of(mobile), "records": [public_id_of(mobil)]},
        user=curator,
    )
    assert result_data(merged)["merge_records"] == {"ok": True, "message": "Merged.", "validation_errors": None}
    assert _tagged_parties(mobile) == sorted([ada.pk, bob.pk])


def test_metadata_marks_a_mergeable_resource() -> None:
    schema = addon_schema(tags_schema.schemas, "console", records.schemas)
    resources = {item.model_label: item for item in schema.angee_resources}
    assert resources["tags.Tag"].mergeable
    wire = {item["modelLabel"]: item for item in schema._schema.extensions["angee"]["resources"]}
    assert wire["tags.Tag"]["mergeable"] is True


def test_redirect_groups_reads_a_subquery_through_one_union_of_its_indexed_arms() -> None:
    """A subquery of survivors compiles to ``pk IN (… UNION ALL …)``, never ``IN (…) OR IN (…)``.

    PostgreSQL cannot estimate a disjunction of two ``IN`` sublinks and plans it as a
    scan of most of the table. Values keep the disjunction, which the indexes serve.
    """

    survivors = Handle._base_manager.filter(platform="email").values("pk")
    for shape in (survivors, Subquery(survivors)):
        sql, _ = Handle._base_manager.redirect_groups(shape).query.sql_with_params()
        assert "UNION ALL" in sql and " OR " not in sql
    sql, _ = Handle._base_manager.redirect_groups([1, 2]).query.sql_with_params()
    assert " OR " in sql and "UNION" not in sql


@settings(deadline=None, max_examples=25, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(survivors=st.integers(min_value=1, max_value=4), data=st.data())
def test_redirect_groups_selects_what_the_disjunction_selects(survivors: int, data: st.DataObject) -> None:
    """Over random one-hop merge graphs, every input shape selects the rows of ``pk IN … OR merged_into IN …``.

    Unselected survivors and their redirects are the unrelated rows; examples roll back.
    """

    targets = data.draw(st.lists(st.integers(min_value=0, max_value=survivors - 1), max_size=6), label="redirects")
    with transaction.atomic(), system_context(reason="test redirect groups merge graph"):
        create = Handle._base_manager.create
        rows = [create(platform="email", value=f"s{index}@example.test") for index in range(survivors)]
        rows += [
            create(platform="email", value=f"r{index}@example.test", merged_into=rows[target])
            for index, target in enumerate(targets)
        ]
        ids = sorted(data.draw(st.sets(st.sampled_from([row.pk for row in rows])), label="survivors"))
        expected = set(
            Handle._base_manager.filter(Q(pk__in=ids) | Q(merged_into_id__in=ids)).values_list("pk", flat=True)
        )
        subquery = Handle._base_manager.filter(pk__in=ids).values("pk")
        for shape in (ids, subquery, Subquery(subquery)):
            assert set(Handle._base_manager.redirect_groups(shape).values_list("pk", flat=True)) == expected
        transaction.set_rollback(True)


@pytest.mark.parametrize(
    ("label", "declaration", "value", "column", "refusal"),
    [
        pytest.param(
            "storage.Folder", "binding_move_reasons", {}, "owner", "changes only through its declared move verb",
            id="binding",
        ),
        pytest.param(
            "messaging.ThreadNotification", "immutable_write_reasons", {}, "user",
            "identity or receipt is immutable", id="immutable",
        ),
        pytest.param(
            "projects.ProjectBinding", "system_write_reasons", (), "content_type",
            "updates require an audited system scope", id="system-written",
        ),
        pytest.param(
            "agents.AgentSession", "merge_contract_references", frozenset(), "user", "rows cannot be edited",
            id="closed-collection",
        ),
        pytest.param(
            "messaging.Thread", "merge_contract_references", frozenset(), "parent_content_type",
            "changes only through its declared move verb", id="contract-releases-its-reference",
        ),
    ],
)
def test_a_column_a_merge_moves_must_admit_the_merge_write(
    monkeypatch: pytest.MonkeyPatch, label: str, declaration: str, value: Any, column: str, refusal: str,
) -> None:
    """``angee.E061`` names a moved column whose write rules refuse the merge reason.

    Each probe admits the merge's write today (a folder's owner, a
    notification's recipient, a binding's system update) or moves it through
    its own contract (a session's user past its closed collection, a thread's
    parent); withdrawing that admission or contract fails the check.
    """

    model = apps.get_model(label)

    def probes() -> list[Any]:
        return [error for error in check_merge_moves() if error.obj is model]

    assert probes() == []
    # Withdraw the declaration where its class makes it (most accumulate along the MRO).
    monkeypatch.setattr(next(owner for owner in model.__mro__ if declaration in owner.__dict__), declaration, value)
    errors = probes()
    assert {error.id for error in errors} == {"angee.E061"}
    assert any(f"{label}.{column} moves in" in error.msg and refusal in error.msg for error in errors)


def test_merge_declarations_name_what_they_govern(monkeypatch: pytest.MonkeyPatch) -> None:
    """A contract's named reference is a field it takes (E064); a binding's verbs are keyed by its columns (E065)."""

    thread, folder = apps.get_model("messaging", "Thread"), apps.get_model("storage", "Folder")

    def ids(model: Any) -> set[str]:
        return {error.id for error in model.check() if error.id in {"angee.E064", "angee.E065"}}

    assert ids(thread) == ids(folder) == set()
    monkeypatch.setattr(thread, "merge_contract_references", frozenset({"no_such_reference"}))
    monkeypatch.setattr(folder, "binding_move_reasons", ("merge",))
    assert (ids(thread), ids(folder)) == ({"angee.E064"}, {"angee.E065"})


def _unite_tree(account: Any, *branches: tuple[str, str | None]) -> dict[str, Any]:
    """Seed one account's tree from ``(key, parent key)`` pairs in creation order."""

    nodes: dict[str, Any] = {}
    for key, parent in branches:
        nodes[key] = UniteNode.objects.create(account=account, key=key, parent=nodes.get(parent))
    return nodes


def _unite_shape(account: Any) -> dict[str, str | None]:
    """Each live node's key under its parent's key in ``account``'s tree."""

    rows = UniteNode._base_manager.filter(account=account, merged_into__isnull=True).select_related("parent")
    return {row.key: row.parent.key if row.parent else None for row in rows}


def test_unite_folds_shared_keys_moves_the_rest_and_hangs_new_branches_under_the_partner() -> None:
    """Two accounts' trees become one: one key is one node, every branch keeps its place, pins follow."""

    with system_context(reason="merge test unite tree"):
        kept, merged = UniteAccount.objects.create(name="kept"), UniteAccount.objects.create(name="merged")
        mine = _unite_tree(kept, ("root", None), ("area", "root"), ("only-kept", "area"))
        theirs = _unite_tree(
            merged, ("root", None), ("area", "root"), ("new", "area"), ("deep", "new"), ("aside", "root"),
        )
        pin_area = UnitePin.objects.create(node=theirs["area"])
        pin_new = UnitePin.objects.create(node=theirs["new"])
        kept.fold([merged])

        assert _unite_shape(kept) == {
            "root": None, "area": "root", "only-kept": "area", "new": "area", "deep": "new", "aside": "root",
        }
        assert _unite_shape(merged) == {}
        for key in ("root", "area"):
            theirs[key].refresh_from_db()
            assert theirs[key].merged_into_id == mine[key].pk
            assert theirs[key].account_id == merged.pk
        pin_area.refresh_from_db()
        pin_new.refresh_from_db()
        assert pin_area.node_id == mine["area"].pk
        assert pin_new.node_id == theirs["new"].pk
        live = UniteNode._base_manager.filter(account=kept, merged_into__isnull=True).select_related("parent")
        for row in live:
            assert row.path.startswith(row.parent.path) if row.parent else True


def test_unite_keeps_the_kept_trees_place_for_a_shared_key() -> None:
    """A key under different parents on each side stays where the kept tree has it; no loop can form."""

    with system_context(reason="merge test unite placement"):
        kept, merged = UniteAccount.objects.create(name="kept"), UniteAccount.objects.create(name="merged")
        _unite_tree(kept, ("p", None), ("q", "p"))
        _unite_tree(merged, ("q", None), ("p", "q"), ("m", "p"), ("loose", None), ("held", "loose"))
        kept.fold([merged])

        assert _unite_shape(kept) == {"p": None, "q": "p", "m": "p", "loose": None, "held": "loose"}


def test_unite_pairs_a_key_the_kept_side_merged_away_with_the_record_it_merged_into() -> None:
    """The kept side already said ``jobs`` is ``work``: the merged side's ``jobs`` folds into ``work``."""

    with system_context(reason="merge test unite redirect"):
        kept, merged = UniteAccount.objects.create(name="kept"), UniteAccount.objects.create(name="merged")
        mine = _unite_tree(kept, ("work", None), ("jobs", None), ("old", "jobs"))
        mine["work"].fold([mine["jobs"]])
        theirs = _unite_tree(merged, ("jobs", None), ("offers", "jobs"))
        kept.fold([merged])

        assert _unite_shape(kept) == {"work": None, "old": "work", "offers": "work"}
        assert UniteNode._base_manager.get(pk=theirs["jobs"].pk).merged_into_id == mine["work"].pk


def test_only_system_work_transplants_a_subtree() -> None:
    with system_context(reason="merge test transplant setup"):
        account, other = UniteAccount.objects.create(name="a"), UniteAccount.objects.create(name="b")
        root = _unite_tree(account, ("root", None))["root"]
    with pytest.raises(PermissionDenied, match="system boundary"):
        root.transplant(None, account=other)


def test_unite_on_a_flat_model_folds_the_shared_key_and_moves_the_others() -> None:
    with system_context(reason="merge test unite flat"):
        kept, merged = UniteAccount.objects.create(name="kept"), UniteAccount.objects.create(name="merged")
        UniteSlot.objects.create(account=kept, key="both")
        UniteSlot.objects.create(account=merged, key="both")
        UniteSlot.objects.create(account=merged, key="theirs")
        kept.fold([merged])

        assert sorted(UniteSlot._base_manager.filter(account=kept).values_list("key", flat=True)) == ["both", "theirs"]
        assert not UniteSlot._base_manager.filter(account=merged).exists()


def test_unite_rolls_the_whole_merge_back_when_a_pair_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pair the model's merge refuses refuses the account merge; nothing moved."""

    def refuse(self: Any, merged: Any) -> None:
        raise ValidationError("These two stay apart.")

    with system_context(reason="merge test unite refusal"):
        kept, merged = UniteAccount.objects.create(name="kept"), UniteAccount.objects.create(name="merged")
        _unite_tree(kept, ("root", None))
        _unite_tree(merged, ("root", None), ("new", "root"))
        monkeypatch.setattr(UniteNode, "validate_unite", refuse)
        with pytest.raises(ValidationError, match="stay apart"):
            kept.fold([merged])

        assert _unite_shape(merged) == {"root": None, "new": "root"}
        assert _unite_shape(kept) == {"root": None}


def test_a_unite_a_model_cannot_make_fails_the_merge_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """``angee.E061`` refuses a UNITE without a unique set to pair on, or that would strand a pair's redirect."""

    monkeypatch.setattr(UniteSlot, "merge_policies", {"account": MergePolicy.UNITE, "key": MergePolicy.UNITE})
    monkeypatch.setattr(UniteSlot._meta, "constraints", ())
    references.cache_clear()
    errors = [error for error in check_merge_moves() if error.obj is UniteSlot]
    assert [error.id for error in errors] == ["angee.E061"]
    assert "one unique set" in errors[0].msg
    monkeypatch.undo()
    references.cache_clear()
    monkeypatch.setattr(UniteAccount, "retains_merged", False)
    errors = [error for error in check_merge_moves() if error.obj is UniteNode]
    assert [error.id for error in errors] == ["angee.E061"]
    assert "stays with the merged record" in errors[0].msg
    assert not [error for error in check_merge_moves() if error.obj is UniteSlot]
