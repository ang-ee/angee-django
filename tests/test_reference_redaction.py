"""Identity-only references never load a hidden label or follow its other edges."""

import pytest
import strawberry
import strawberry_django
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import actor_context, system_context
from rebac.display import is_display_row
from strawberry import auto
from strawberry.schema.config import StrawberryConfig

from angee.base.models.base import record_display_label
from angee.base.models.identity import RecordRef
from angee.graphql.node import AngeeNode
from angee.graphql.relations import RecordPointerType, actor_scoped_relation_expression, actor_scoped_to_one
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
        assert RecordRef.format_label("scopedemo.ProposalTarget", hidden.sqid, readable_label="Secret name") == "Secret name"


@pytest.mark.django_db
def test_user_projection_has_only_its_identity():
    user = get_user_model().objects.create_user(username="private-handle", first_name="Private", last_name="Person")
    with CaptureQueriesContext(connection) as queries:
        projected = RecordPointerType.identity_only_row(type(user), user.pk)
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
