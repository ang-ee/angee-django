"""Unreadable references never load a hidden label or follow other edges; to-one references show display fields."""

import pytest
import strawberry
import strawberry_django
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import PermissionDenied, actor_context, display, evaluator_scope, system_context
from rebac.display import is_display_row
from rebac.graphql.strawberry_django import optimize
from strawberry import auto
from strawberry.schema.config import StrawberryConfig

from angee.base.models.base import record_display_label
from angee.base.refs import redacted_reference, render_reference
from angee.graphql.node import AngeeNode
from angee.graphql.relations import actor_scoped_relation_expression, actor_scoped_to_one
from angee.graphql.schema import AngeeSchema
from tests.scopedemo.models import ProposalTarget


@strawberry_django.type(ProposalTarget)
class ReferenceProjectionNode(AngeeNode):
    name: auto
    parent: "ReferenceProjectionNode | None" = actor_scoped_to_one("parent")

    @strawberry.field
    def computed(self) -> str:
        # An identity-only row has no name: executing this would raise.
        return self.name.upper()


@pytest.mark.django_db
def test_hidden_reference_is_type_and_id_while_readable_label_is_unchanged():
    reader = get_user_model().objects.create_user(username="reference-projection-reader")
    owner = get_user_model().objects.create_user(username="reference-projection-owner")
    with system_context(reason="test.reference.redaction"):
        hidden = ProposalTarget.objects.create(name="Secret name", owner=owner)
        source = ProposalTarget.objects.create(name="Public source", owner=reader, parent=hidden)
    resolve = actor_scoped_to_one("parent").base_resolver.wrapped_func
    with actor_context(reader):
        projected = resolve(source)
        assert projected.pk == hidden.pk and is_display_row(projected)
        with CaptureQueriesContext(connection) as queries:
            assert projected.name is None
            assert projected.parent_id is None
            assert record_display_label(projected) == f"scopedemo.ProposalTarget {hidden.sqid}"
        assert len(queries) == 0
        assert not hidden.with_actor(reader).has_access("read")
        assert not ProposalTarget.objects.filter(pk=hidden.pk).exists()
        rows = ProposalTarget.objects.filter(pk=source.pk)
        expression = actor_scoped_relation_expression(rows, "parent__name")
        assert rows.annotate(label=expression).values_list("label", flat=True).get() == (
            f"scopedemo.ProposalTarget {hidden.sqid}"
        )
    with actor_context(owner):
        assert resolve(source).name == "Secret name"
        assert render_reference("scopedemo.ProposalTarget", hidden.sqid, readable_label="Secret name") == "Secret name"


@pytest.mark.django_db
def test_user_projection_has_only_its_identity():
    user = get_user_model().objects.create_user(username="private-handle", first_name="Private", last_name="Person")
    with CaptureQueriesContext(connection) as queries:
        projected = redacted_reference(type(user), user.pk)
        assert record_display_label(projected) == f"{user._meta.label} {user.sqid}"
        assert projected.username is None and projected.first_name is None and projected.email is None
    assert len(queries) == 0
    assert user._meta.rebac_display_fields == (user._meta.pk.name,)


@pytest.mark.django_db
def test_graphql_display_rows_do_not_execute_detail_resolvers():
    reader = get_user_model().objects.create_user(username="reference-detail-reader")
    owner = get_user_model().objects.create_user(username="reference-detail-owner")
    with system_context(reason="test.reference.detail"):
        hidden = ProposalTarget.objects.create(name="Secret detail", owner=owner)
        source = ProposalTarget.objects.create(name="Readable", owner=reader, parent=hidden)

    @strawberry.type
    class Query:
        @strawberry.field
        def source(self) -> ReferenceProjectionNode:
            return source

    schema = AngeeSchema(query=Query, config=StrawberryConfig(auto_camel_case=False))
    with actor_context(reader):
        result = schema.execute_sync("{ source { name computed parent { id display_name name computed } } }")
    assert result.errors is None
    assert result.data == {
        "source": {
            "name": "Readable",
            "computed": "READABLE",
            "parent": {
                "id": hidden.sqid,
                "display_name": f"scopedemo.ProposalTarget {hidden.sqid}",
                "name": None,
                "computed": None,
            },
        }
    }


@strawberry_django.type(ProposalTarget)
class DisplayFieldNode(AngeeNode):
    name: str | None = strawberry_django.field()
    locked_value: str | None = strawberry_django.field()
    parent: "DisplayFieldNode | None" = strawberry_django.field()
    reference: "DisplayFieldNode | None" = actor_scoped_to_one("parent")

    @strawberry.field
    def computed(self) -> str | None:
        # A display row holds no unreadable detail: executing this would read a hidden name.
        return self.name.upper()


def declare_display_fields(monkeypatch, request, how, declared):
    """Declare ``ProposalTarget``'s display fields in its ``Meta``, or through REBAC over a ``Meta`` naming its key."""

    if how == "meta":
        monkeypatch.setattr(ProposalTarget._meta, "rebac_display_fields", declared, raising=False)
        return
    monkeypatch.setattr(ProposalTarget._meta, "rebac_display_fields", ("id",), raising=False)
    display.declare(ProposalTarget, *declared)
    request.addfinalizer(lambda: display.declare(ProposalTarget))


@pytest.mark.django_db
@pytest.mark.parametrize(("how", "declared"), [
    ("meta", ("name",)), ("rebac", ("name",)), ("meta", ("id",)), ("meta", ("name", "parent")),
])
def test_a_joined_or_single_row_reference_shows_its_declared_display_fields(
    settings, monkeypatch, request, how, declared,
):
    # A row REBAC joins beside a readable one is delivered as a display row with the non-relation columns REBAC
    # names the model's display fields; REBAC's own declaration wins over the Meta. A declaration of the key alone
    # stays identity-only; undeclared columns, a declared relation and computed fields read null. The reference
    # actor_scoped_to_one answers for a row no page prefetched reads its target on the relation's own to-one
    # prefetch level for that row alone, so REBAC delivers the same display row.
    settings.REBAC_DISPLAY_FIELDS = "fallback"
    reader = get_user_model().objects.create_user(username="display-field-reader")
    owner = get_user_model().objects.create_user(username="display-field-owner")
    with system_context(reason="test.reference.display_fields"):
        grandparent = ProposalTarget.objects.create(name="Hidden grandparent", owner=owner)
        hidden = ProposalTarget.objects.create(name="Shown name", locked_value="hidden", owner=owner,
                                               parent=grandparent)
        source = ProposalTarget.objects.create(name="Readable", owner=reader, parent=hidden)

    @strawberry.type
    class Query:
        @strawberry.field
        def joined(self) -> DisplayFieldNode:
            return ProposalTarget.objects.rebac_select_related("parent").get(pk=source.pk)

        @strawberry.field
        def unjoined(self) -> DisplayFieldNode:
            return ProposalTarget.objects.get(pk=source.pk)

    schema = AngeeSchema(query=Query, config=StrawberryConfig(auto_camel_case=False))
    shown = "Shown name" if "name" in declared else None
    declare_display_fields(monkeypatch, request, how, declared)
    with actor_context(reader):
        result = schema.execute_sync("""{
            joined { name parent { id display_name name locked_value computed parent { id } } }
            unjoined { reference { id name locked_value redacted_fields } }
        }""")
        # Answering a joined display column reads nothing more than its identity does.
        counts = []
        for document in ("{ joined { parent { id } } }", "{ joined { parent { id name } } }"):
            with CaptureQueriesContext(connection) as queries:
                assert schema.execute_sync(document).errors is None
            counts.append(len(queries))
    assert not hidden.with_actor(reader).has_access("read")
    assert result.errors is None
    assert result.data["joined"] == {
        "name": "Readable",
        "parent": {
            "id": hidden.sqid,
            "display_name": f"scopedemo.ProposalTarget {hidden.sqid}",
            "name": shown,
            "locked_value": None,
            "computed": None,
            "parent": None,
        },
    }
    reference = result.data["unjoined"]["reference"]
    assert (reference["id"], reference["name"], reference["locked_value"]) == (hidden.sqid, shown, None)
    assert "locked_value" in reference["redacted_fields"]
    assert ("name" in reference["redacted_fields"]) is (shown is None)
    assert counts[0] == counts[1]


@pytest.mark.django_db
def test_a_list_of_prefetched_unreadable_references_shows_their_display_fields_at_one_cost(settings, monkeypatch):
    # A list's references are read on one to-one prefetch level: REBAC delivers a target the reader may not read
    # as a display row with its declared display fields and keeps a readable target whole, and the query count
    # does not grow with the list.
    settings.REBAC_DISPLAY_FIELDS = "fallback"
    monkeypatch.setattr(ProposalTarget._meta, "rebac_display_fields", ("name",), raising=False)
    reader = get_user_model().objects.create_user(username="display-list-reader")
    owner = get_user_model().objects.create_user(username="display-list-owner")
    with system_context(reason="test.reference.display_list"):
        for index in range(3):
            target = ProposalTarget.objects.create(
                name=f"Shown {index}", locked_value=f"locked {index}", owner=reader if index == 2 else owner,
            )
            ProposalTarget.objects.create(name=f"Readable {index}", owner=reader, parent=target)

    @strawberry.type
    class Query:
        @strawberry.field
        def sources(self, info: strawberry.Info, names: list[str]) -> list[DisplayFieldNode]:
            return list(optimize(ProposalTarget.objects.filter(name__in=names).order_by("name"), info))

    schema = AngeeSchema(query=Query, config=StrawberryConfig(auto_camel_case=False))
    document = "query($names: [String!]!) { sources(names: $names) { name reference { name locked_value } } }"
    answers, counts = [], []
    with actor_context(reader):
        for size in (1, 3):
            names = [f"Readable {index}" for index in range(size)]
            with CaptureQueriesContext(connection) as queries:
                result = schema.execute_sync(document, variable_values={"names": names})
            assert result.errors is None
            answers.append(result.data["sources"])
            counts.append(len(queries))
    assert answers == [
        [{"name": "Readable 0", "reference": {"name": "Shown 0", "locked_value": None}}],
        [
            {"name": "Readable 0", "reference": {"name": "Shown 0", "locked_value": None}},
            {"name": "Readable 1", "reference": {"name": "Shown 1", "locked_value": None}},
            {"name": "Readable 2", "reference": {"name": "Shown 2", "locked_value": "locked 2"}},
        ],
    ]
    assert counts[0] == counts[1]


@pytest.mark.django_db
def test_a_trashable_target_reads_on_its_prefetch_level_once_it_declares_its_trash_flag(settings, monkeypatch):
    # A trashable model's default manager filters is_trashed on the to-one prefetch level actor_scoped_to_one reads,
    # and REBAC refuses a level filtering a column its display rows hide; declaring the flag, as angee.E066 requires,
    # lets the level read, and the target the reader may not read is its display row.
    settings.REBAC_DISPLAY_FIELDS = "fallback"
    party_model = apps.get_model("parties", "Party")
    reader = get_user_model().objects.create_user(username="trash-flag-reader")
    with system_context(reason="test.reference.trash_flag"):
        introducer = party_model.objects.create(display_name="Hidden introducer")
        introduced = party_model.objects.create(display_name="Introduced", introduced_by=introducer)
    root = party_model._base_manager.get(pk=introduced.pk)
    resolve = actor_scoped_to_one("introduced_by").base_resolver.wrapped_func
    monkeypatch.setattr(party_model._meta, "rebac_display_fields", ("id",), raising=False)
    with actor_context(reader), pytest.raises(PermissionDenied, match="is_trashed"):
        resolve(root)
    monkeypatch.setattr(party_model._meta, "rebac_display_fields", ("id", "is_trashed"), raising=False)
    with actor_context(reader):
        shown = resolve(root)
    assert shown.pk == introducer.pk and is_display_row(shown)


@pytest.mark.django_db
def test_a_single_row_reference_costs_two_statements_for_a_display_row_and_one_for_a_readable_target(
    settings, monkeypatch,
):
    # A root no page prefetched reads its target on the relation's own level for that row alone: the readable rows,
    # then, for a target the reader may not read, the display row REBAC delivers: two statements on the target's
    # table, against one for a readable target. REBAC's own schema revision reads are left out of the count.
    settings.REBAC_DISPLAY_FIELDS = "fallback"
    monkeypatch.setattr(ProposalTarget._meta, "rebac_display_fields", ("name",), raising=False)
    reader = get_user_model().objects.create_user(username="single-row-reader")
    owner = get_user_model().objects.create_user(username="single-row-owner")
    with system_context(reason="test.reference.single_row_cost"):
        roots = {
            target_owner: ProposalTarget.objects.create(
                name=f"Source of {target_owner}", owner=reader,
                parent=ProposalTarget.objects.create(name=f"Target of {target_owner}", owner=target_owner),
            ).pk
            for target_owner in (owner, reader)
        }
    resolve = actor_scoped_to_one("parent").base_resolver.wrapped_func
    counts, names = {}, {}
    table = ProposalTarget._meta.db_table
    with actor_context(reader), evaluator_scope():
        resolve(ProposalTarget._base_manager.get(pk=roots[owner]))  # The reader's grant profile, read once.
        for target_owner, pk in roots.items():
            root = ProposalTarget._base_manager.get(pk=pk)
            with CaptureQueriesContext(connection) as queries:
                related = resolve(root)
            counts[target_owner] = sum(f'"{table}"' in query["sql"] for query in queries)
            names[target_owner] = (related.name, is_display_row(related))
    assert names == {owner: (f"Target of {owner}", True), reader: (f"Target of {reader}", False)}
    assert counts == {owner: 2, reader: 1}


Agent = apps.get_model("agents", "Agent")
Activity = apps.get_model("projects", "Activity")
ActivityType = apps.get_model("projects", "ActivityType")
Task = apps.get_model("projects", "Task")


@strawberry_django.type(get_user_model())
class DisplayUserNode(AngeeNode):
    first_name: str | None = strawberry_django.field()
    last_name: str | None = strawberry_django.field()
    agent: "DisplayAgentNode | None" = actor_scoped_to_one("agent")


@strawberry_django.type(Agent)
class DisplayAgentNode(AngeeNode):
    name: str | None = strawberry_django.field()
    description: str | None = strawberry_django.field()
    user: DisplayUserNode | None = actor_scoped_to_one("user")


@strawberry_django.type(ActivityType)
class DisplayActivityTypeNode(AngeeNode):
    key: str | None = strawberry_django.field()
    name: str | None = strawberry_django.field()


@strawberry_django.type(Activity)
class DisplayActivityNode(AngeeNode):
    title: str | None = strawberry_django.field()
    activity_type: DisplayActivityTypeNode | None = actor_scoped_to_one("activity_type")


def page_and_single_row(model, node, pk, selection):
    """Answer ``selection`` for one row, read on an optimized page and as a root no page prefetched."""

    @strawberry.type
    class Query:
        @strawberry.field
        def page(self, info: strawberry.Info) -> list[node]:  # type: ignore[valid-type]
            return list(optimize(model.objects.filter(pk=pk), info))

        @strawberry.field
        def single(self) -> node:  # type: ignore[valid-type]
            return model._base_manager.get(pk=pk)

    schema = AngeeSchema(query=Query, config=StrawberryConfig(auto_camel_case=False))
    result = schema.execute_sync(f"{{ page {{ {selection} }} single {{ {selection} }} }}")
    assert result.errors is None, [error.original_error for error in result.errors]
    [page] = result.data["page"]
    return page, result.data["single"]


@pytest.mark.django_db
def test_a_forward_and_a_reverse_one_to_one_reference_show_their_display_fields(settings, monkeypatch):
    # Agent.user and its reverse, User.agent, are one-to-one levels: the agent's owner may not read its service
    # user, nor the service user its agent, and each sees the other's declared display fields, on a page and for a
    # single row alike. Agent declares its lifecycle too, as angee.E066 requires of a transition-guarded state:
    # REBAC hides a column by assigning it, which the state's transition guard refuses on a loaded row.
    settings.REBAC_DISPLAY_FIELDS = "fallback"
    user_model = get_user_model()
    monkeypatch.setattr(user_model._meta, "rebac_display_fields", ("id", "first_name"), raising=False)
    monkeypatch.setattr(Agent._meta, "rebac_display_fields", ("id", "name", "lifecycle"), raising=False)
    owner = user_model.objects.create_user(username="one-to-one-owner")
    with system_context(reason="test.reference.one_to_one"):
        agent = Agent.objects.create(name="Owned agent", description="Hidden", owner=owner)
        user_model._base_manager.filter(pk=agent.user_id).update(first_name="Service", last_name="Hidden")
        service = user_model._base_manager.get(pk=agent.user_id)
    with actor_context(owner):
        forward = page_and_single_row(Agent, DisplayAgentNode, agent.pk, "name user { id first_name last_name }")
    with actor_context(service):
        reverse = page_and_single_row(
            user_model, DisplayUserNode, service.pk, "id agent { id name description }",
        )
    shown_user = {"id": service.sqid, "first_name": "Service", "last_name": None}
    assert forward == ({"name": "Owned agent", "user": shown_user},) * 2
    shown_agent = {"id": agent.sqid, "name": "Owned agent", "description": None}
    assert reverse == ({"id": service.sqid, "agent": shown_agent},) * 2


@pytest.mark.django_db
@pytest.mark.parametrize(("declared", "name"), [(("id", "name"), "Hidden call"), ((), None)])
def test_a_to_field_reference_shows_its_display_fields_or_its_identity(settings, monkeypatch, declared, name):
    # Activity.activity_type keys on ActivityType.key, which a guest may not read. A declaring model's target is its
    # display row; one declaring none is its identity alone, resolved from the key on a page as for a single row.
    settings.REBAC_DISPLAY_FIELDS = "fallback"
    monkeypatch.setattr(ActivityType._meta, "rebac_display_fields", declared, raising=False)
    guest = get_user_model().objects.create_user(username="to-field-guest")
    with system_context(reason="test.reference.to_field"):
        kind = ActivityType.objects.create(key="hidden-call", name="Hidden call")
        task = Task.objects.create(title="Guest task", owner=guest)
        activity = Activity.objects.schedule(task, title="Call back", assignee=guest, activity_type=kind.key)
    with actor_context(guest):
        assert not ActivityType.objects.filter(pk=kind.pk).exists()
        answers = page_and_single_row(
            Activity, DisplayActivityNode, activity.pk, "title activity_type { id key name }",
        )
    shown = {"id": kind.sqid, "key": None, "name": name}
    assert answers == ({"title": "Call back", "activity_type": shown},) * 2
