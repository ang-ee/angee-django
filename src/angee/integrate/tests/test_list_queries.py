"""Connector labels keep the same scope and query count across a list page."""

from functools import partial

import pytest
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from rebac import SubjectRef, actor_context, system_context

from angee.base.testing.permissions import grant_test_relation
from angee.base.testing.queries import assert_flat_list_queries
from angee.graphql.testing.documents import measure_graphql_document
from angee.graphql.testing.schemas import addon_schema
from angee.integrate import schema as integrate_schema
from angee.integrate.states import StreamKind
from angee.integrate.testing.records import current_stream, make_integration

Channel = apps.get_model("messaging", "Channel")
RecordLink = apps.get_model("integrate", "RecordLink")


@pytest.mark.django_db
@pytest.mark.parametrize("field", ["source_label", "source_url"])
@pytest.mark.parametrize("non_user", [False, True])
def test_record_link_source_fields_are_flat(field, non_user, record_property):
    bridge = make_integration("list-link", model=Channel)
    actor = bridge.owner
    user = None
    if non_user:
        with system_context(reason="fixtures.load"):
            group = apps.get_model("iam", "Group").objects.create(name="Source readers")
            actor = SubjectRef.of("auth/group", str(group.pk), "member")
            grant_test_relation(bridge.integration_ptr, "viewer", actor)
            hidden = make_integration("hidden-link", model=Channel)
            hidden_stream = current_stream(hidden, "contacts", kind=StreamKind.RECORD_REPLICA)
            RecordLink.objects.observe(hidden_stream, "hidden")
        user = AnonymousUser()
    links = []

    def make_rows(size):
        with system_context(reason="tests.record_link.seed"):
            stream = current_stream(bridge, "contacts", kind=StreamKind.RECORD_REPLICA)
            links.extend(RecordLink.objects.observe(stream, f"person:{index}") for index in range(size))

    schema = addon_schema(integrate_schema.schemas, "console")
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema, user=user), root="record_links", selection=f"id {field}",
        make_rows=make_rows, actor=actor,
    )
    with actor_context(actor):
        expected = {link.sqid: getattr(RecordLink.objects.get(pk=link.pk), field) for link in links}
    assert {row["id"]: row[field] for row in reads[1].data["record_links"]} == expected
    record_property("queries_2_and_12", [read.statements for read in reads])
