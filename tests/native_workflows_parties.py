"""Identity and mapped same_as pair reviews using real domain and engine owners."""

from types import SimpleNamespace

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TransactionTestCase
from rebac import RelationshipTuple, actor_context, system_context, to_object_ref, to_subject_ref, write_relationships
from rebac.roles import grant as grant_role

from angee.base.models.identity import public_id_of
from angee.jobs.testing import capture_task_sends
from angee.workflows.testing.drivers import (
    decide,
    load_workflow,
    run_until,
    start_run,
)
from angee.workflows_celery.testing import deliver_decision_wakes
from angee.workflows_parties.steps import IdentityReview, IdentityReviewConfig

Party = apps.get_model("parties", "Party")
Address = apps.get_model("parties", "Address")
Handle = apps.get_model("parties", "Handle")
Decision = apps.get_model("decisions", "Decision")
StepRun = apps.get_model("workflows", "StepRun")
StepAttempt = apps.get_model("workflows", "StepAttempt")


class PartyWorkflowTests(TransactionTestCase):
    """Installed graphs retain typed choices and use the resolver's standing writes."""

    def setUp(self):
        """Create independent run actor and reviewer, intercepting transport only."""
        self.sent = self.enterContext(capture_task_sends())
        call_command("rebac", "sync", verbosity=0)
        with system_context(reason="party review participants"):
            self.admin = get_user_model().objects.create_user(username="party-review-admin", audience="member")
            grant_role(actor=self.admin, role="angee/role:admin")
            self.reviewer = get_user_model().objects.create_user(username="party-reviewer")
            self.other = get_user_model().objects.create_user(username="party-other")
        self.identity = load_workflow("angee.workflows_parties.parties_identity_review", actor=self.admin)
        self.dedupe = load_workflow("angee.workflows_parties.parties_dedupe", actor=self.admin)

    def party(self, name="Original name", *, owner=None):
        """Use normal ownership for fixtures rather than temporary review grants."""
        with actor_context(owner or self.reviewer):
            return Party.objects.create(display_name=name)

    def run_identity(self, party, *, proposed=None, actor=None, workflow=None, **values):
        """Start the installed one-node review through its public input contract."""
        run = start_run(
            workflow or self.identity,
            actor=actor or self.admin,
            input={
                "party_id": public_id_of(party),
                "assignee": public_id_of(self.reviewer),
                "proposed": proposed or {"name": "Reviewed name"},
                "context": {"source": "directory"},
                **values,
            },
        )
        run_until(run)
        return run

    def decisions(self, run):
        """Select retained answers through the execution relationship."""
        return list(Decision.system_queryset().filter(requesting_steps__run=run).order_by("pk"))

    def answer(self, run, key="name"):
        """Exercise the real frozen form, decision transition and workflow wakeup."""
        self.assertTrue(
            self.decisions(run),
            list(StepAttempt.system_queryset().filter(step_run__run=run).values_list("stacktrace", flat=True)),
        )
        decision = self.decisions(run)[0]
        result = decide(decision, actor=self.reviewer, chosen=key if isinstance(key, list) else [key])
        self.assertFalse(result.is_open)
        self.assertEqual(deliver_decision_wakes(self.sent, decision.pk), [1])
        run_until(run)
        return result

    def test_identity_name_address_and_handle_apply_as_resolver(self):
        party = self.party()
        with actor_context(self.reviewer):
            handle = Handle.objects.create(platform="email", value="reviewed@example.test")
            link = party.with_actor(self.reviewer).statements.set(
                aspect="handle", handle=handle, values={}, confidence=0.4
            )
        run = self.run_identity(
            party,
            proposed={
                "name": "Reviewed name",
                "address": {"street": "17 Sample Lane", "city": "Example"},
                "handle": {"statement_id": public_id_of(link), "evidence": "Confirmed by directory owner"},
            },
        )
        traces = StepAttempt.system_queryset().filter(step_run__run=run).values_list("stacktrace", flat=True)
        self.assertTrue(self.decisions(run), list(traces))
        decision = self.decisions(run)[0]
        self.assertEqual(decision.kind, "review-party-identity")
        self.assertIsNone(decision.requester_id)
        self.assertEqual(decision.context["facts"][0]["value"]["name"], "Original name")
        for alternative in decision.proposal["alternatives"]:
            for actions in alternative["actions"].values():
                self.assertNotIn("record", actions)
                self.assertTrue(all(operation == {} for operation in actions["fields"].values()))
        self.answer(run, ["name", "address", "handle"])
        party = Party.system_queryset().get(pk=party.pk)
        self.assertEqual(
            (run.status, run.outcome, party.display_name),
            ("succeeded", "applied", "Reviewed name"),
            list(StepAttempt.system_queryset().filter(step_run__run=run).values_list("stacktrace", flat=True)),
        )
        self.assertEqual(party.updated_by_id, self.admin.pk)
        address = Address.system_queryset().get(party=party)
        self.assertEqual(
            (address.street, address.label, address.created_by_id), ("17 Sample Lane", "Primary", self.admin.pk)
        )
        self.assertTrue(
            Party.statements.with_actor(self.reviewer).filter(
                subject=party,
                handle=handle,
                rank=Party.statements.model.StatementRank.PREFERRED,
                snak=Party.statements.model.StatementSnak.VALUE,
            ).exists()
        )
        self.assertEqual(run.output["context"], {"source": "directory"})

    def test_matching_identity_skips_admission(self):
        party = self.party()
        run = self.run_identity(party, proposed={"name": party.display_name})
        self.assertEqual((run.status, run.outcome), ("succeeded", "unchanged"))
        self.assertFalse(self.decisions(run))

    def test_direct_correction_then_keep_leaves_the_current_identity(self):
        party = self.party()
        run = self.run_identity(party)
        with actor_context(self.reviewer):
            party.display_name = "Changed during review"
            party.save(update_fields=["display_name"])
        self.answer(run, "keep")
        self.assertEqual(run.outcome, "unchanged")
        self.assertEqual(Party.system_queryset().get(pk=party.pk).display_name, "Changed during review")

    def test_apply_checks_the_identity_hash_frozen_when_asked(self):
        party = self.party()
        run = self.run_identity(party)
        with actor_context(self.reviewer):
            party.display_name = "Changed during review"
            party.save(update_fields=["display_name"])
        self.answer(run, "name")
        self.assertEqual(run.status, "failed")
        self.assertEqual(Party.system_queryset().get(pk=party.pk).display_name, "Changed during review")
        self.assertIn("identity changed", StepAttempt.system_queryset().filter(step_run__run=run).last().error)

    def test_reject_and_escalate_without_identity_write(self):
        party = self.party()
        for action, outcome in (("reject", "rejected"), ("escalate", "escalated")):
            with self.subTest(action=action):
                run = self.run_identity(party)
                self.answer(run, action)
                self.assertEqual(run.outcome, outcome)
                self.assertEqual(Party.system_queryset().get(pk=party.pk).display_name, party.display_name)

    def test_non_admin_self_service_uses_existing_standing_access(self):
        party = self.party()
        with actor_context(self.admin):
            self.identity.grant_record_access("starter", self.reviewer)
        run = self.run_identity(party, actor=self.reviewer, assignee="")
        self.answer(run)
        self.assertEqual((run.status, run.outcome), ("succeeded", "applied"))

    def test_asking_actor_requires_its_own_write_permission(self):
        party = self.party()
        with actor_context(self.admin):
            self.identity.grant_record_access("starter", self.other)
            party.grant_record_access("reader", self.other)
            write_relationships(
                [RelationshipTuple(to_object_ref(self.reviewer), "directory_reader", to_subject_ref(self.other))]
            )
        run = self.run_identity(party, actor=self.other)
        self.answer(run)
        self.assertEqual(run.status, "failed")
        self.assertEqual(Party.system_queryset().get(pk=party.pk).display_name, party.display_name)
        self.assertIn("PermissionDenied", StepAttempt.system_queryset().filter(step_run__run=run).last().stacktrace)

    def test_unreadable_current_evidence_is_not_disclosed_to_assignee(self):
        party = self.party()
        # An address another writer of the party added: its creator reads it, the reviewing owner does not.
        with system_context(reason="party review unreadable address"):
            Address.objects.create(party=party, street="Private address", created_by=self.other)
        run = self.run_identity(party)
        self.assertEqual(run.status, "failed")
        self.assertFalse(self.decisions(run))

    def answerer_workflow(self, party):
        """Opt into human application while the initiator retains only standing reads."""
        workflow = load_workflow({
            "nodes": {"identity": {"step": "parties_identity_review", "config": {"apply_as": "answerer"}}},
            "results": [{"from": "identity", "when": ["applied", "unchanged", "rejected", "escalated"]}],
        }, key="answerer_identity", actor=self.admin)
        with actor_context(self.admin):
            workflow.grant_record_access("starter", self.other)
            party.grant_record_access("reader", self.other)
            write_relationships([
                RelationshipTuple(to_object_ref(self.reviewer), "directory_reader", to_subject_ref(self.other)),
            ])
        return workflow

    def test_answerer_changes_use_human_authority_and_preserve_private_evidence(self):
        party = self.party()
        workflow = self.answerer_workflow(party)
        with actor_context(self.reviewer):
            handle = Handle.objects.create(platform="email", value="human-reviewed@example.test")
            handle.grant_record_access("reader", self.other)
            link = party.with_actor(self.reviewer).statements.set(
                aspect="handle", handle=handle, values={}, confidence=0.4,
            )
        self.assertFalse(party.with_actor(self.other).has_access("write"))
        self.assertFalse(handle.with_actor(self.other).has_access("write"))
        run = self.run_identity(party, workflow=workflow, actor=self.other, proposed={
            "name": "Human reviewed name",
            "address": {"street": "31 Private Lane", "city": "Example"},
            "handle": {"statement_id": public_id_of(link)},
        })
        self.answer(run, ["name", "address", "handle"])
        self.assertEqual((run.status, run.outcome, run.run_as_id), ("succeeded", "applied", self.other.pk))
        party = Party.system_queryset().get(pk=party.pk)
        address = Address.system_queryset().get(party=party)
        self.assertEqual((party.display_name, party.updated_by_id), ("Human reviewed name", self.reviewer.pk))
        self.assertEqual(address.created_by_id, self.reviewer.pk)
        with system_context(reason="test identity application attribution"):
            version = party.history.select_related("changeset").order_by("history_id").last()
            self.assertEqual(version.changeset.actor_ref, str(to_subject_ref(self.reviewer)))
        self.assertTrue(Party.statements.with_actor(self.reviewer).filter(
            subject=party, handle=handle, rank=Party.statements.model.StatementRank.PREFERRED,
        ).exists())
        self.assertFalse(party.with_actor(self.other).has_access("write"))
        self.assertFalse(handle.with_actor(self.other).has_access("write"))
        self.assertFalse(address.with_actor(self.other).has_access("read"))
        self.assertFalse(apps.get_model("workflows", "StepRecord").system_queryset().filter(
            run=run, content_type=ContentType.objects.get_for_model(Address), object_id=address.pk,
        ).exists())

    def test_answerer_permission_is_rechecked_after_answer_before_apply(self):
        party = self.party()
        workflow = self.answerer_workflow(party)
        with actor_context(self.admin):
            party.grant_record_access("reader", self.reviewer)
        run = self.run_identity(party, workflow=workflow, proposed={
            "name": "Revoked edit", "address": {"street": "Must not be created"},
        })
        decision = self.decisions(run)[0]
        decide(decision, actor=self.reviewer, chosen=["name", "address"])
        with actor_context(self.reviewer):
            party = party.with_actor(self.reviewer)
            party.owner = self.admin
            party.save(update_fields=["owner"])
        self.assertFalse(party.with_actor(self.reviewer).has_access("write"))
        self.assertEqual(deliver_decision_wakes(self.sent, decision.pk), [1])
        run_until(run)
        self.assertEqual(run.status, "failed")
        self.assertEqual(Party.system_queryset().get(pk=party.pk).display_name, "Original name")
        self.assertFalse(Address.system_queryset().filter(party=party).exists())
        self.assertIn("PermissionDenied", StepAttempt.system_queryset().filter(step_run__run=run).last().stacktrace)

    def test_answerer_hash_detects_a_concurrent_private_identity_change(self):
        party = self.party()
        workflow = self.answerer_workflow(party)
        run = self.run_identity(party, workflow=workflow, actor=self.other)
        with actor_context(self.admin):
            hidden = Address.objects.create(party=party, street="Private concurrent address")
        self.assertFalse(hidden.with_actor(self.reviewer).has_access("read"))
        self.answer(run)
        self.assertEqual(run.status, "failed")
        self.assertEqual(Party.system_queryset().get(pk=party.pk).display_name, "Original name")
        self.assertIn("identity changed", StepAttempt.system_queryset().filter(step_run__run=run).last().error)

    def test_answerer_nonmutating_choices_need_no_party_write(self):
        party = self.party(owner=self.admin)
        workflow = self.answerer_workflow(party)
        party.with_actor(self.admin).grant_record_access("reader", self.reviewer)
        for choice, outcome in (("keep", "unchanged"), ("reject", "rejected"), ("escalate", "escalated")):
            with self.subTest(choice=choice):
                run = self.run_identity(party, workflow=workflow, actor=self.other)
                self.answer(run, choice)
                self.assertEqual((run.status, run.outcome), ("succeeded", outcome))
        self.assertEqual(Party.system_queryset().get(pk=party.pk).display_name, "Original name")

    def test_answerer_mode_refuses_a_missing_answerer_without_falling_back(self):
        party = self.party()
        ctx = SimpleNamespace(
            actor=self.admin, config=IdentityReviewConfig(apply_as="answerer"),
            input=SimpleNamespace(party_id=public_id_of(party)), load=lambda *_args: party,
        )
        with self.assertRaisesMessage(ValidationError, "configured applying actor"):
            IdentityReview().apply(ctx, SimpleNamespace(verdict=["name"], answered_by=None))
        self.assertEqual(Party.system_queryset().get(pk=party.pk).display_name, "Original name")

    def test_demo_resources_supply_browsable_identity_and_same_as_pairs(self):
        ledger = apps.get_model("resources", "Resource").objects
        ledger.load_xref("angee.iam.user_admin", model=get_user_model(), actor=self.admin, allow_non_dev=True)
        sample, left, right = (
            ledger.load_xref(f"angee.workflows_parties.{key}", model=Party, actor=self.admin, allow_non_dev=True)
            for key in ("identity_sample", "duplicate_left", "duplicate_right")
        )
        for key in ("duplicate_left_phone", "duplicate_right_phone"):
            ledger.load_xref(f"angee.workflows_parties.{key}", model=Handle, actor=self.admin, allow_non_dev=True)
        self.assertEqual(sample.display_name, "Directory sample")
        with actor_context(self.admin):
            with system_context(reason="test same-as rule"):
                Party.objects.reconcile_same_as()
            candidates = Party.objects.same_as_pairs()
        self.assertEqual([(pair.left.pk, pair.right.pk) for pair in candidates], [(left.pk, right.pk)])

    def same_as_pair(self, prefix):
        """Two handles, aliases of one Gmail mailbox, share their person-matching key."""
        left, right = self.party(f"{prefix} left"), self.party(f"{prefix} right")
        with actor_context(self.reviewer):
            Handle.objects.create(platform="email", value=f"{prefix}.pair@gmail.com", party=left)
            Handle.objects.create(platform="email", value=f"{prefix}pair@gmail.com", party=right)
        with system_context(reason="test same-as rule"):
            Party.objects.reconcile_same_as()
        return left, right

    def test_map_reviews_each_pair_and_composes_merge_dismiss_and_skip(self):
        pairs = [self.same_as_pair(name) for name in ("alpha", "bravo", "charlie", "delta")]
        run = start_run(self.dedupe, actor=self.admin, input={"assignee": public_id_of(self.reviewer)})
        run_until(run)
        decisions = self.decisions(run)
        self.assertEqual(len(decisions), 4)
        map_step = StepRun.system_queryset().get(run=run, node_key="review_pairs")
        self.assertEqual(
            list(map_step.map_rows().with_actor(self.admin).order_by("map_index").values_list("map_index", flat=True)),
            [0, 1, 2, 3],
        )
        for decision, action in zip(
            decisions,
            ("merge_left", "keep", "skip", "merge_right"),
            strict=True,
        ):
            result = decide(decision, actor=self.reviewer, chosen=[action])
            self.assertFalse(result.is_open)
            self.assertEqual(deliver_decision_wakes(self.sent, decision.pk), [1])
        run_until(run)
        self.assertEqual((run.status, run.outcome), ("succeeded", "done"))
        self.assertEqual(
            [item["outcome"] for item in run.output],
            ["merge_left", "kept_separate", "skipped", "merge_right"],
        )
        self.assertEqual(Party.system_queryset().get(pk=pairs[0][1].pk).merged_into_id, pairs[0][0].pk)
        self.assertEqual(Party.system_queryset().get(pk=pairs[3][0].pk).merged_into_id, pairs[3][1].pk)
        self.assertTrue(
            pairs[1][0]
            .same_as.for_pair(*pairs[1])
            .statements.current()
            .filter(
                applied=True,
                snak=Party.statements.model.StatementSnak.NO_VALUE,
            )
            .exists()
        )
        with actor_context(self.reviewer):
            remaining = Party.objects.same_as_pairs()
        self.assertEqual([(pair.left.pk, pair.right.pk) for pair in remaining], [(pairs[2][0].pk, pairs[2][1].pk)])

    def test_empty_and_non_admin_scoped_same_as_scans(self):
        self.same_as_pair("hidden")
        with actor_context(self.admin):
            self.dedupe.grant_record_access("starter", self.other)
        run = start_run(self.dedupe, actor=self.other, input={"assignee": public_id_of(self.other)})
        run_until(run)
        self.assertEqual((run.status, run.outcome, run.output), ("succeeded", "done", []))
        self.assertFalse(self.decisions(run))

    def test_same_as_evidence_requires_assignee_read_on_the_supporting_handles(self):
        left, right = self.same_as_pair("private")
        with system_context(reason="a separate owner controls the shared handle evidence"):
            Handle.objects.filter(party__in=(left, right)).update(created_by=self.other)
        run = start_run(self.dedupe, actor=self.admin, input={"assignee": public_id_of(self.reviewer)})
        run_until(run)
        self.assertEqual((run.status, run.outcome), ("failed", "error"))
        self.assertFalse(self.decisions(run))
        attempt = StepAttempt.system_queryset().filter(step_run__run=run, result="failed").get()
        self.assertIn("declared permission", attempt.error)
        self.assertEqual(Party.objects.with_actor(self.reviewer).same_as_pairs(), [])

    def test_same_as_merge_replay_is_idempotent_and_a_different_merge_stays_intact(self):
        for prefix, same_target in (("repeat", True), ("changed", False)):
            with self.subTest(same_target=same_target):
                left, right = self.same_as_pair(prefix)
                run = start_run(self.dedupe, actor=self.admin, input={"assignee": public_id_of(self.reviewer)})
                run_until(run)
                decision = self.decisions(run)[0]
                survivor = left if same_target else self.party("Another survivor")
                with actor_context(self.reviewer):
                    survivor.with_actor(self.reviewer).merge(records=[right.public_id])
                decide(decision, actor=self.reviewer, chosen=["merge_left"])
                self.assertEqual(deliver_decision_wakes(self.sent, decision.pk), [1])
                run_until(run)
                self.assertEqual(Party.system_queryset().get(pk=right.pk).merged_into_id, survivor.pk)
                if same_target:
                    self.assertEqual((run.status, run.output[0]["output"]["result"]), ("succeeded", "already_merged"))
                else:
                    self.assertEqual(run.status, "failed")
                    self.assertEqual(len(self.decisions(run)), 1)
                    self.assertEqual(self.decisions(run)[0].verdict, ["merge_left"])
