"""Inference provider list reads keep their SQL cost independent of page size."""

from functools import partial

import pytest
from django.apps import apps
from django.db import connection
from django.test.utils import CaptureQueriesContext
from graphql import get_named_type, is_leaf_type, is_object_type, is_required_argument
from rebac import actor_context

from angee.agents import schema as agents_schema
from angee.agents.testing.providers import make_provider
from angee.base.testing.queries import assert_flat_list_queries
from angee.graphql.capabilities import held_permissions, permission_annotations
from angee.graphql.testing.documents import measure_graphql_document
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_platform_admin, create_user
from angee.integrate import schema as integrate_schema


@pytest.mark.django_db
@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.parametrize(("root", "selection"), [
    ("inference_providers", "id"), ("integrations", "id inference_provider { id }"),
])
def test_provider_fields_are_flat(root, selection, admin, record_property):
    actor = (create_platform_admin if admin else create_user)("provider-list-reader")
    schema = addon_schema(integrate_schema.schemas, "console", agents_schema.schemas)
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root=root, selection=selection, actor=actor,
        make_rows=lambda size: [make_provider(f"list-provider-{i}", owner=actor) for i in range(size)],
    )
    record_property("queries_2_and_12", [read.statements for read in reads])


@pytest.mark.django_db
def test_provider_whole_row_is_flat(record_property):
    """Match the scanner's combined selection, including interactions between hints."""
    actor = create_platform_admin("provider-whole-row-reader")
    schema = addon_schema(integrate_schema.schemas, "console", agents_schema.schemas)
    node = get_named_type(schema._schema.query_type.fields["inference_providers"].type)
    selections = []
    for name, field in node.fields.items():
        if any(is_required_argument(arg) for arg in field.args.values()):
            continue
        target = get_named_type(field.type)
        if is_leaf_type(target):
            selections.append(name)
        elif is_object_type(target):
            leaf = "id" if "id" in target.fields else next(
                (key for key, value in target.fields.items() if is_leaf_type(get_named_type(value.type))), None,
            )
            if leaf:
                selections.append(f"{name} {{ {leaf} }}")
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root="inference_providers", selection=" ".join(selections),
        actor=actor, make_rows=lambda size: [make_provider(f"full-provider-{i}", owner=actor) for i in range(size)],
    )
    record_property("queries_2_and_12", [read.statements for read in reads])


@pytest.mark.django_db
def test_permission_annotations_keep_parent_owner_and_actor():
    actor, outsider = create_user("permission-owner"), create_user("permission-outsider")
    provider = make_provider("permission-provider", owner=actor)
    parent = apps.get_model("integrate", "Integration")
    child = type(provider)
    with actor_context(actor):
        annotations = {**permission_annotations(parent, ("write",)), **permission_annotations(child, ("write",))}
        row = child.objects.annotate(**annotations).get(pk=provider.pk)
        with CaptureQueriesContext(connection) as queries:
            assert held_permissions(row, ("write",), model=parent) == {"write"}
            assert held_permissions(row, ("write",)) == {"write"}
        assert not queries
    with actor_context(outsider):
        assert not held_permissions(row, ("write",), model=parent)
        assert not held_permissions(row, ("write",))
