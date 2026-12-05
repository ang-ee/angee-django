"""Shared fixtures for work contracts on the isolated, emitted model graph."""

from copy import deepcopy
from types import SimpleNamespace

from django.apps import apps
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings
from rebac import RelationshipTuple, actor_context, system_context, to_object_ref, to_subject_ref, write_relationships
from rebac.backends import backend
from rebac.roles import grant
from rebac.schema.parser import parse_zed
from rebac.testing import install_schema

from angee.graphql.testing.documents import graphql_request


class WorkCase(TransactionTestCase):
    __test__ = False

    def setUp(self):
        settings = override_settings(REBAC_SUPERUSER_BYPASS=False)
        settings.enable()
        self.addCleanup(settings.disable)
        for app, names in (
            ("work", ("Queue", "Stage", "Cycle")),
            ("projects", ("Task", "Project", "Milestone", "Link")),
            ("spaces", ("Membership",)),
            ("parties", ("Person",)),
            ("messaging", ("ThreadFollower", "ThreadNotification")),
        ):
            for name in names:
                setattr(self, name, apps.get_model(app, name))
        for name in ("owner", "manager", "moderator", "member", "viewer", "assignee", "reader", "outsider", "admin"):
            setattr(self, name, self.person(name))
        with system_context(reason="tests.work.setup"):
            grant(actor=self.admin, role="angee/role:admin")
            self.queue = self.Queue.objects.create(
                name="Operations",
                key="OPS",
                owner=self.manager,
                provision_stages=False,
                triage_enabled=True,
            )
            self.stages = {}
            for position, (name, category, flags) in enumerate(
                (
                    ("Triage", "triage", {}),
                    ("Ready", "unstarted", {}),
                    ("Doing", "started", {}),
                    ("Completed", "completed", {}),
                    ("Declined", "canceled", {}),
                    ("Active", "started", {"rule_owned": True}),
                    ("Final", "completed", {"rule_owned": True}),
                    ("Canceled", "canceled", {"rule_owned": True}),
                    ("Duplicate", "duplicate", {}),
                )
            ):
                self.stages[name] = self.Stage.objects.create(
                    queue=self.queue,
                    name=name,
                    category=category,
                    position=position,
                    **flags,
                )
        self.membership(self.member)
        self.membership(self.viewer, role="viewer")
        self.membership(self.moderator, role="moderator")

    def person(self, name):
        return get_user_model().objects.create_person_as_system(
            username=name,
            email=f"{name}@example.test",
            reason="tests.work.person",
            audience="member",
        )

    def membership(self, user, *, queue=None, role="member", **fields):
        with system_context(reason="tests.work.membership"):
            return self.Membership.objects.create(
                group=(queue or self.queue).group_ptr,
                party=self.Person._base_manager.get(user=user),
                role=role,
                is_confirmed=True,
                **fields,
            )

    def task(self, stage="Ready", **fields):
        values = {
            "title": "Request", "queue": self.queue, "owner": self.owner,
            "stage": self.stages[stage] if stage is not None else None,
        }
        values.update(fields)
        with system_context(reason="tests.work.task"):
            return self.Task.objects.create(**values).unsudo()

    def as_user(self, row, user=None):
        return type(row)._base_manager.get(pk=row.pk).with_actor(user or self.owner)

    def share(self, row, user, relation="reader"):
        with system_context(reason="tests.work.share"):
            write_relationships([RelationshipTuple(to_object_ref(row), relation, to_subject_ref(user))])

    def scoped(self, row, user, permission="read"):
        rows = type(row).objects.with_actor(user).with_action(permission).scoped().filter(pk=row.pk)
        sql, _ = rows.query.sql_with_params()
        self.assertIn("SELECT", sql)
        return rows.exists()

    def recipients(self, message):
        return set(self.ThreadNotification._base_manager.filter(message=message).values_list("user_id", flat=True))

    def graphql(self, query, variables, *, user=None, bucket="public"):
        """Execute one composed-schema document as ``user`` and return its data."""

        # The composed GraphQL surface exists only inside the emitted host.
        from angee.graphql.schema import GraphQLSchemas

        user = user or self.owner
        request = graphql_request(user)
        with actor_context(user):
            result = (
                GraphQLSchemas.from_discovery()
                .build(bucket)
                .execute_sync(query, variable_values=variables, context_value=SimpleNamespace(request=request))
            )
        self.assertIsNone(result.errors, result.errors)
        return result.data


def withhold_assignees(case: TransactionTestCase) -> None:
    """Contribute a test-only queue exclusion through the native fragment seam."""
    original = backend().schema()
    schema = deepcopy(original)
    fragment = parse_zed("""definition work/queue {
        relation excluded: auth/user // rebac:field=tasks__assignee
        permission withheld = excluded
    }""").definitions[0]
    schema.definitions = [
        definition.extend(relations=fragment.relations, permission_arms=fragment.permissions)
        if definition.resource_type == "work/queue"
        else definition
        for definition in schema.definitions
    ]
    install_schema(schema)
    case.addCleanup(install_schema, original)
