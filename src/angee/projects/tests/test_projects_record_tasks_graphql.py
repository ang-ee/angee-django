"""The composed GraphQL surface for record tasks: schedule, list, complete and the catalog."""

from types import SimpleNamespace
from unittest import mock

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rebac import PermissionDenied, actor_context, generic_target, system_context

from angee.graphql.testing.documents import graphql_request
from angee.work.testing.fixtures import WorkCase

LIST = """
    query Tasks($model: String!, $id: ID!) {
      record_tasks(model_label: $model, record_id: $id) {
        id title status activity_type setup_state overdue_milestone_count
        assignee { id } subject { label model_label record_id } task_actions
      }
    }
"""
SCHEDULE = """
    mutation Schedule($model: String!, $id: ID!, $title: String!, $assignee: ID, $due: Date) {
      schedule_record_task(input: {
        model_label: $model, record_id: $id, title: $title, assignee: $assignee, due_date: $due,
        activity_type: "call"
      }) { ok message id }
    }
"""


class RecordTaskGraphQLTests(WorkCase):

    __test__ = True
    def setUp(self):
        super().setUp()
        with system_context(reason="tests.record_tasks.setup"):
            activity_types = apps.get_model("projects", "ActivityType")
            activity_types.objects.create(key="todo", name="To do", glyph="circle-check")
            activity_types.objects.create(key="call", name="Call", glyph="phone")
            self.record_row = self.Project.objects.create(title="Supplier onboarding", owner=self.owner)
        self.share(self.record_row, self.reader)
        self.share(self.record_row, self.assignee)
        self.record = {"model": "projects.Project", "id": self.record_row.sqid}

    def raw(self, query, variables, user):
        """Execute one console document as ``user`` and return the whole result, errors included."""

        from angee.graphql.schema import GraphQLSchemas

        request = graphql_request(user)
        with actor_context(user):
            return GraphQLSchemas.from_discovery().build("console").execute_sync(
                query, variable_values=variables, context_value=SimpleNamespace(request=request),
            )

    def schedule(self, title, due):
        scheduled = self.graphql(
            SCHEDULE, {**self.record, "title": title, "assignee": self.assignee.sqid, "due": due}, bucket="console",
        )["schedule_record_task"]
        self.assertTrue(scheduled["ok"], scheduled["message"])
        return scheduled["id"]

    def test_schedule_list_and_complete_through_the_generic_task_verb(self):
        self.schedule("Confirm the bank change", "2026-03-05")
        (row,) = self.graphql(LIST, self.record, user=self.reader, bucket="console")["record_tasks"]
        self.assertEqual(row["subject"], {
            "label": "Supplier onboarding", "model_label": "projects.Project", "record_id": self.record_row.sqid,
        })
        self.assertEqual((row["activity_type"], row["assignee"]["id"]), ("call", self.assignee.sqid))
        # A reader of the record reads its task but closes nothing; its writer closes it.
        self.assertEqual(row["task_actions"], [])
        (own,) = self.graphql(LIST, self.record, bucket="console")["record_tasks"]
        self.assertTrue({"complete", "drop"} <= set(own["task_actions"]), own["task_actions"])
        kinds = self.graphql("query Kinds { activity_types { key } }", {}, user=self.reader, bucket="console")
        self.assertEqual({kind["key"] for kind in kinds["activity_types"]}, {"todo", "call"})

        completed = self.graphql("""
            mutation Complete($id: ID!) { complete_task(id: $id, feedback: "Confirmed.") { ok message } }
        """, {"id": row["id"]}, bucket="console")["complete_task"]
        self.assertTrue(completed["ok"], completed["message"])
        task = self.Task._base_manager.get(title="Confirm the bank change")
        self.assertEqual(task.status, "done")

    def test_the_list_is_ordered_server_side_and_costs_the_same_for_more_rows(self):
        self.schedule("Later", "2026-05-01")

        def listed():
            with CaptureQueriesContext(connection) as queries:
                rows = self.graphql(LIST, self.record, user=self.reader, bucket="console")["record_tasks"]
            return [row["title"] for row in rows], len(queries)

        listed()  # Warm the per-process caches the first request fills.
        titles, one = listed()
        self.assertEqual(titles, ["Later"])
        self.schedule("Sooner", "2026-04-01")
        self.schedule("Also sooner", "2026-04-01")
        titles, three = listed()
        self.assertEqual(titles, ["Also sooner", "Sooner", "Later"])
        self.assertEqual(three, one)

    def test_a_reader_cannot_schedule_and_an_outsider_lists_nothing(self):
        refused = self.raw("""
            mutation Schedule($model: String!, $id: ID!) {
              schedule_record_task(input: {model_label: $model, record_id: $id, title: "No"}) { ok }
            }
        """, self.record, self.reader)
        self.assertTrue(refused.errors)
        self.assertEqual(refused.errors[0].extensions.get("code"), "PERMISSION_DENIED")
        self.schedule("Hidden", "2026-03-05")
        hidden = self.raw(
            "query T($model: String!, $id: ID!) { record_tasks(model_label: $model, record_id: $id) { id } }",
            self.record, self.outsider,
        )
        self.assertFalse(hidden.errors, hidden.errors)
        self.assertEqual(hidden.data["record_tasks"], [])


    def test_a_reader_is_refused_before_the_task_is_validated(self):
        """A reader of the record gets the save's own refusal, and the task's validators never run."""

        spy = mock.Mock(side_effect=ValidationError("Not a title.", code="invalid"))
        with mock.patch.object(self.Task._meta.get_field("title"), "validators", [spy]), actor_context(self.reader):
            with self.assertRaises(PermissionDenied) as refused:
                self.Task.objects.schedule(self.record_row, title="Refused", activity_type="call")
            candidate = self.Task(
                title="Refused",
                assignee_id=self.reader.pk,
                due_date=timezone.localdate(),
                activity_type_id="call",
                **generic_target(self.record_row).lookups(self.Task, "subject"),
            )
            with self.assertRaises(PermissionDenied) as saved:
                candidate.save()
        self.assertEqual(str(refused.exception), str(saved.exception))
        spy.assert_not_called()
        self.assertFalse(self.Task._base_manager.filter(title="Refused").exists())

    def test_a_person_takes_tasks_as_the_party_it_is(self):
        row = self.Person._base_manager.get(user=self.owner)
        self.share(row.party_ptr, self.owner, "editor")
        person = {"model": "parties.Person", "id": row.sqid}
        scheduled = self.raw(SCHEDULE, {**person, "title": "Call back"}, self.owner)
        self.assertFalse(scheduled.errors, scheduled.errors)
        self.assertTrue(scheduled.data["schedule_record_task"]["ok"], scheduled.data["schedule_record_task"]["message"])
        listed = self.raw(LIST, person, self.owner)
        self.assertFalse(listed.errors, listed.errors)
        self.assertEqual(
            [(task["title"], task["subject"]["model_label"]) for task in listed.data["record_tasks"]],
            [("Call back", "parties.Party")],
        )

    def test_a_record_type_that_takes_no_tasks_is_refused_naming_those_that_do(self):
        queue = {"model": "work.Queue", "id": self.queue.sqid}
        with self.assertNoLogs("angee.graphql.schema", level="ERROR"):
            listed = self.raw(LIST, queue, self.owner)
            scheduled = self.raw(SCHEDULE, {**queue, "title": "No"}, self.owner)
        # A task's subject edge declares which record types take tasks; chatter is not the gate.
        self.assertEqual([error.extensions.get("code") for error in listed.errors], ["VALIDATION"])
        self.assertIn("Task may target only", listed.errors[0].message)
        self.assertFalse(scheduled.errors, scheduled.errors)
        self.assertFalse(scheduled.data["schedule_record_task"]["ok"])
        self.assertIn("Task may target only", scheduled.data["schedule_record_task"]["message"])

    def test_transfer_permissions_are_projected_and_project_transfer_retains_attribution(self):
        query = """query($id: String!) { projects_by_pk(id: $id) { permissions owner { id } } }"""
        values = {"id": self.record_row.sqid}
        own = self.graphql(query, values, bucket="console")["projects_by_pk"]
        reader = self.graphql(query, values, user=self.reader, bucket="console")["projects_by_pk"]
        self.share(self.record_row, self.assignee, "editor")
        editor = self.graphql(query, values, user=self.assignee, bucket="console")["projects_by_pk"]
        self.assertIn("transfer", own["permissions"])
        self.assertNotIn("transfer", reader["permissions"])
        self.assertTrue({"write", "share"} <= set(editor["permissions"]))
        self.assertNotIn("transfer", editor["permissions"])
        task = self.task()
        task_row = self.graphql(
            """query($id: String!) { project_tasks_by_pk(id: $id) { permissions } }""",
            {"id": task.sqid}, bucket="console",
        )["project_tasks_by_pk"]
        self.assertNotIn("transfer", task_row["permissions"])
        created_by = self.record_row.created_by_id
        mutation = """mutation($id: ID!, $owner: ID) {
            transfer_project_ownership(id: $id, owner: $owner) { ok }
        }"""
        for user in (self.reader, self.assignee):
            refused = self.graphql(mutation, {**values, "owner": self.reader.sqid}, user=user, bucket="console")
            self.assertFalse(refused["transfer_project_ownership"]["ok"])
            self.record_row.refresh_from_db()
            self.assertEqual(self.record_row.owner_id, self.owner.pk)
        accepted = self.graphql(mutation, {**values, "owner": self.reader.sqid}, bucket="console")
        self.assertTrue(accepted["transfer_project_ownership"]["ok"])
        self.record_row.refresh_from_db()
        self.assertEqual(self.record_row.owner_id, self.reader.pk)
        self.assertEqual(self.record_row.created_by_id, created_by)
