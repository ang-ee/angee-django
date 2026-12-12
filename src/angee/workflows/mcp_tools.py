"""Workflow authoring and running tools through the actor-scoped GraphQL tool seam.

Six tools cover the whole loop: list the step types, create a workflow, read it, save its
whole draft, start a run of the published version and explain the run. No tool publishes:
a person publishes in Studio.
"""

from fastmcp import FastMCP

from angee.mcp.graphql import ACTION_RESULT, GraphQLTool, register_graphql_tools

_NOTES = ("notes", ("attempt", "tone", "message", "kind"))

_FIT_RULE = (
    "Before you say an existing workflow meets a request, compare the request with what that workflow "
    "actually reads (its sources, URLs, pages and inputs) and produces; when none fits, say so plainly."
)


def register(server: FastMCP) -> None:
    """Expose the six workflow tools an assistant builds and runs a workflow with."""

    register_graphql_tools(server, [
        GraphQLTool(
            name="list_step_types", schema="console", operation="workflow_step_choices", id_arg="id",
            args=("search", "offset", "category"), limit_arg="limit",
            fields=("key", "label", "category", "summary", "outcomes", "config_schema", "input_schema",
                    "output_schema", "schema_depends_on_config", "example"),
            description="List the step types a workflow's nodes can use, by the workflow's sqid, each with its "
            "config, input and output schemas, outcomes and an example node that saves as a draft node. "
            "Needs read access to the workflow. Find steps with search, one plain word such as http, page, agent "
            "or table, matched without case against each step's key, label, category and summary; advance "
            "offset for more.",
        ),
        GraphQLTool(
            name="create_workflow", schema="console", operation="insert_workflow_one", flatten="object",
            fields=("sqid", "key", "name", "draft_revision"), writes="created", source_label="name",
            description="Create an empty, unpublished workflow from a unique snake_case key, a name, an optional "
            "description and an optional subject_model (the app_label.Model a run works on); it opens at "
            "/workflows/<sqid>. Needs permission to create workflows and refuses a key in use. " + _FIT_RULE,
        ),
        GraphQLTool(
            name="read_workflow_draft", schema="console", operation="workflow_by_pk", id_arg="id",
            fields=("sqid", "key", "name", "description", "subject_model", "draft", "draft_revision", "layout",
                    ("published", ("number", "created_at"))),
            description="Read a workflow by sqid: its draft, the draft_revision edit_draft needs, its layout and "
            "its published version number. Needs write access to read the draft. " + _FIT_RULE,
        ),
        GraphQLTool(
            name="edit_draft", schema="console", operation="save_workflow_draft", id_arg="id",
            args=("draft", "layout", "expected_revision"),
            fields=("ok", "revision", "summary", ("diagnostics", ("node", "path", "code", "message"))),
            description="Save a whole draft against the draft_revision you read; returns ok, the revision, a "
            "one-line summary and each issue with its path in the draft. A blocking issue returns ok false and "
            "saves nothing; a changed revision is refused. layout is optional, a flat map of node key to [x, y] "
            "such as {\"fetch\": [0, 0]}; leave it out to keep the current positions. Needs write access; saving "
            "never publishes.",
        ),
        GraphQLTool(
            name="start_run", schema="console", operation="start_workflow_run_without_subject",
            id_arg="workflow_id", args=("input", "request_key"), fields=ACTION_RESULT,
            description="Start a run of a workflow's published version by the workflow's sqid, as you, with an "
            "input object ({} for none) and a request_key you reuse to replay safely; sqid in the result is the "
            "run, which opens at /workflows/runs/<sqid> and which explain_run reads. Needs comment access; only "
            "for a workflow with no subject model, and ok is false with no published version.",
        ),
        GraphQLTool(
            name="explain_run", schema="console", operation="workflowrun_by_pk", id_arg="id",
            fields=("sqid", "workflow_name", "status", "outcome", "failure_reason",
                    ("step_runs", ("node_key", "label", "status", "outcome", "failure_reason", "attempt", _NOTES))),
            description="Explain a run by sqid: its status and outcome, and each step's status, failure reason, "
            "attempts and notes. Needs read access to the run.",
        ),
    ])
