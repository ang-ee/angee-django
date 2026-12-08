"""The documented per-record create admission belongs to the template detail form."""

import pytest

from angee.graphql.testing.documents import measure_graphql_document
from angee.iam.testing import create_platform_admin
from angee.messaging_templates.tests.test_messaging_templates import _row, _schema


@pytest.mark.django_db
def test_override_admission_declares_its_per_record_cost(record_property):
    actor = create_platform_admin("template-list-cost")
    for index in range(12):
        _row("layout", f"list-layout-{index}", baseline=index % 2 == 0,
             source="<div>{% block content %}{% endblock %}</div>",
             text_source="{% block content %}{% endblock %}")
    schema = _schema()
    document = "query($limit: Int!) { message_templates(limit: $limit) { id can_override } }"
    reads = []
    for size in (2, 12):
        measure_graphql_document(schema, document, {"limit": size}, actor=actor)
        reads.append(measure_graphql_document(schema, document, {"limit": size}, actor=actor))
    assert [len(read.data["message_templates"]) for read in reads] == [2, 12]
    assert "Per-record" in schema._schema.get_type("MessageTemplateType").fields["can_override"].description
    record_property("queries_2_and_12", [read.statements for read in reads])
