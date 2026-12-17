"""Identity list fields preserve native field redaction while selecting their columns."""

from functools import partial

import pytest

from angee.base.testing.queries import assert_flat_list_queries
from angee.graphql.testing.documents import measure_graphql_document
from angee.graphql.testing.schemas import addon_schema
from angee.iam import schema as iam_schema
from angee.iam.testing import create_platform_admin, create_user


@pytest.mark.django_db
@pytest.mark.parametrize(("root", "field"), [
    ("users", "preferences"), ("rebac_relationships", "relation"),
    ("rebac_relationships", "caveat_name"), ("rebac_relationships", "subject_relation"),
])
def test_identity_fields_are_flat(iam_admin, root, field, record_property):
    expected = {iam_admin.sqid: {}}
    def make_rows(size):
        for i in range(size):
            user = (create_platform_admin if root == "rebac_relationships" else create_user)(f"list-identity-{i}")
            user.update_preferences({"private": i})
            expected[user.sqid] = {"private": i}

    schema = addon_schema(iam_schema.schemas, "console")
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root=root, selection=f"id {field}",
        actor=iam_admin, make_rows=make_rows,
    )
    if field == "preferences":
        assert all(row[field] == expected[row["id"]] for row in reads[1].data[root])
    record_property("queries_2_and_12", [read.statements for read in reads])


@pytest.mark.django_db
def test_preferences_follow_the_actor_scope():
    owner = create_user("preferences-owner")
    owner.update_preferences({"private": "owner"})
    outsider = create_user("preferences-outsider")
    schema = addon_schema(iam_schema.schemas, "console")
    document = "{ users { id preferences redacted_fields } }"
    own = measure_graphql_document(schema, document, {}, actor=owner)
    peer = measure_graphql_document(schema, document, {}, actor=outsider)
    assert next(row for row in own.data["users"] if row["id"] == owner.sqid)["preferences"] == {"private": "owner"}
    assert owner.sqid not in {row["id"] for row in peer.data["users"]}
