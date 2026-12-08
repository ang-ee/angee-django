"""A task's stage label survives redaction of its operational queue."""

from types import SimpleNamespace

from django.test import RequestFactory
from rebac import actor_context

from angee.graphql.schema import GraphQLSchemas
from angee.work.testing.fixtures import WorkCase


class TaskStatusTests(WorkCase):

    __test__ = True
    def test_task_reader_gets_status_without_queue_access(self):
        task = self.task(stage="Ready")
        self.share(task, self.reader)
        for schema_name in ("public", "console"):
            request = RequestFactory().post(f"/graphql/{schema_name}/")
            request.user = self.reader
            with actor_context(self.reader):
                result = (
                    GraphQLSchemas.from_discovery()
                    .build(schema_name)
                    .execute_sync(
                        "query Status($id: String!) { project_tasks_by_pk(id: $id) {"
                        " stage_name stage { id name redacted_fields } queue { id name redacted_fields } } }",
                        variable_values={"id": str(task.sqid)},
                        context_value=SimpleNamespace(request=request),
                    )
                )
            self.assertIsNone(result.errors, result.errors)
            row = result.data["project_tasks_by_pk"]
            self.assertEqual(row["stage_name"], "Ready")
            for name, related in (("stage", self.stages["Ready"]), ("queue", self.queue)):
                self.assertFalse(related.with_actor(self.reader).has_access("read"))
                self.assertEqual(row[name]["id"], related.sqid)
                self.assertIsNone(row[name]["name"])
                self.assertIn("name", row[name]["redacted_fields"])
