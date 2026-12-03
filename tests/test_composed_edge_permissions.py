"""Compiler backing and discovery across independently declared resource edges."""

from rebac.backends import backend as rebac_backend
from rebac.checks import check_field_backed_relations


def test_composed_edge_target_relations_pass_the_backing_check(db: None) -> None:
    schema = rebac_backend().schema()
    for resource_type, relations in (
        ("storage/file_attachment", {"task", "drive", "mti_parent"}),
        ("knowledge/record_binding", {"task", "project", "record_vault", "mti_parent"}),
        ("projects/link", {"project", "task"}),
        ("projects/project_binding", {"drive", "folder", "integration", "thread", "vault"}),
        ("portfolio/update", {"project", "initiative"}),
        ("messaging/thread_attachment", {"file", "task", "project", "round", "chatter_doc"}),
    ):
        definition = schema.get_definition(resource_type)
        assert definition is not None
        assert relations <= {relation.name for relation in definition.relations}
    assert [issue for issue in check_field_backed_relations() if issue.id == "rebac.E009"] == []
