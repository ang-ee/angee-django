"""Compiler backing and discovery across independently declared resource edges."""

from rebac.backends import backend as rebac_backend
from rebac.checks import check_field_backed_relations


def test_composed_edge_target_relations_pass_the_backing_check(db: None) -> None:
    schema = rebac_backend().schema()
    for resource_type, relations in (
        ("storage/file", {"home__storage_drive", "home__storage_folder", "home__projects_task"}),
        ("knowledge/record_binding", {"root__knowledge_page", "root__knowledge_vault"}),
        ("projects/link", {"root__projects_project", "root__projects_task"}),
        ("portfolio/update", {"root__projects_project", "root__portfolio_initiative"}),
        ("messaging/part", {"root__messaging_thread", "root__integrate_integration"}),
    ):
        definition = schema.get_definition(resource_type)
        assert definition is not None
        assert relations <= {relation.name for relation in definition.relations}
    assert schema.get_definition("storage/file_attachment") is None
    assert schema.get_definition("projects/project_binding") is None
    assert [issue for issue in check_field_backed_relations() if issue.id == "rebac.E009"] == []
