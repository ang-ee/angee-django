"""Contact list projections keep related reads bounded by the page."""

from functools import partial

import pytest
from django.apps import apps
from rebac import system_context

from angee.base.testing.queries import assert_flat_list_queries
from angee.graphql.testing.documents import measure_graphql_document
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.parties import schema as parties_schema

Person = apps.get_model("parties", "Person")
Organization = apps.get_model("parties", "Organization")
Handle = apps.get_model("parties", "Handle")
Address = apps.get_model("parties", "Address")


@pytest.mark.django_db
@pytest.mark.parametrize(("root", "field"), [
    (root, field) for root in ("parties", "people")
    for field in ("concrete_kind", "handles { id }", "addresses { id }", "merge_scalar_fields")
] + [("organizations", "handles { id }")])
def test_contact_fields_are_flat(root, field, record_property):
    actor = create_user("contact-list-reader")

    def make_rows(size):
        with system_context(reason="tests.contact_list.seed"):
            model = Organization if root == "organizations" else Person
            for index in range(size):
                party = model.objects.create(display_name=f"Contact {index}", owner=actor)
                Handle.objects.create(party=party, platform="email", value=f"contact-{index}@example.com")
                Address.objects.create(party=party)

    schema = addon_schema(parties_schema.schemas, "console")
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root=root, selection=f"id {field}",
        make_rows=make_rows, actor=actor,
    )
    record_property("queries_2_and_12", [read.statements for read in reads])
