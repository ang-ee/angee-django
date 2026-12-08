"""Evidence resources preserve immutable writes and independent source access."""


import pytest

from angee.extraction import schema as evidence_schema
from angee.extraction.testing.fixtures import evidence as evidence
from angee.graphql.testing.schemas import addon_schema
from angee.messaging.testing.fixtures import part_tree as part_tree
from angee.storage.testing import drive as drive


@pytest.fixture
def schema():
    return addon_schema(evidence_schema.schemas, "console")


def test_evidence_resources_expose_reads_without_generic_mutations(schema):
    resources = {resource.model_label for resource in schema.angee_resources}
    assert resources == {
        "extraction.Extraction", "extraction.ExtractionSource",
        "extraction.ExtractionPage", "extraction.ExtractionPart",
    }
    assert schema._schema.mutation_type is None
    for name in ("extraction", "extractionsource", "extractionpage", "extractionpart"):
        assert {name, f"{name}_by_pk", f"{name}_aggregate"} <= set(schema._schema.query_type.fields)




