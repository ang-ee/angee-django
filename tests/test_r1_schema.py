"""The release schema is verified on the compiler's concrete model graph."""

from tests.composed_host import run_composed_tests


def test_r1_schema(tmp_path, subtests):
    run_composed_tests(
        tmp_path, subtests, app=('angee.extraction', 'angee.proposals'),
        sqlite=('tests.r1_schema.R1SchemaTests',),
    )
