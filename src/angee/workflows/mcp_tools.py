"""Workflow authoring and run-reading tools through the actor-scoped GraphQL tool seam.

An assistant reads the step types and a workflow, saves a whole draft against the
revision it read, and reads why a run ended. Saving returns the draft's issues;
no tool publishes: a person publishes in Studio.
"""

from fastmcp import FastMCP

from angee.mcp.graphql import GraphQLTool, register_graphql_tools

_NOTES = ("notes", ("attempt", "tone", "message", "kind"))


def register(server: FastMCP) -> None:
    """Expose step types, workflow reads, draft saves and run explanations."""

    register_graphql_tools(server, [
        GraphQLTool(
            name="list_step_types", schema="console", operation="workflow_step_choices", id_arg="id",
            args=("offset",), limit_arg="limit",
            fields=("key", "label", "summary", "outcomes", "input_schema", "output_schema", "schema_depends_on_config"),
            description="List the step types a workflow's nodes can use, by the workflow's sqid: each type's key, "
            "summary, outcomes, and input and output JSON schemas. A null schema with schema_depends_on_config "
            "means the node's config decides it; save a draft to check a configured node. Types are in key "
            "order; advance offset by the number returned for more.",
        ),
        GraphQLTool(
            name="read_workflow", schema="console", operation="workflow_by_pk", id_arg="id",
            fields=("sqid", "key", "name", "description", "subject_model", "draft", "draft_revision", "layout",
                    ("published", ("number", "created_at"))),
            description="Read a workflow by sqid: its draft document, the draft_revision to pass to edit_draft, "
            "its node layout and its published version number.",
        ),
        GraphQLTool(
            name="edit_draft", schema="console", operation="save_workflow_draft", id_arg="id",
            args=("draft", "layout", "expected_revision"),
            fields=("revision", ("diagnostics", ("node", "path", "code", "message"))),
            description="Save a whole workflow draft (every node change at once) against the draft_revision read "
            "from read_workflow; a changed draft refuses the save. Returns the new revision and the draft's "
            "issues. Saving never publishes: a person publishes in Studio.",
        ),
        GraphQLTool(
            name="explain_run", schema="console", operation="workflowrun_by_pk", id_arg="id",
            fields=("sqid", "workflow_name", "status", "outcome", "failure_reason",
                    ("step_runs", ("node_key", "label", "status", "outcome", "failure_reason", "attempt", _NOTES))),
            description="Explain a workflow run by sqid: its status and outcome, and each step's status, failure "
            "reason, attempts and notes in attempt order.",
        ),
    ])
