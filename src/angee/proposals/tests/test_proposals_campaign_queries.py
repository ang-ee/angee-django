"""Native list projections keep bounded query counts at five and fifty rows."""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest
from django.apps import apps
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import actor_context, system_context

from angee.base.testing.queries import is_rebac_revision_read, statement_body, statement_startswith
from angee.graphql.capabilities import held_permissions, permission_annotations
from angee.graphql.deletion import DeletePreview
from angee.proposals.testing.campaign import ProposalCampaign, as_actor
from angee.proposals.testing.campaign import campaign as campaign
from angee.proposals.testing.campaign import campaign_schema as campaign_schema

Proposal = apps.get_model("proposals", "Proposal")
Round = apps.get_model("proposals", "Round")
Task = apps.get_model("projects", "Task")

# django-zed-rebac owns these fixed policy reads. Application row
# reads and roster expansion have separate exact guards below.
# Projection guards run only on a fetch, sharing one schema operation across
# selected columns; reading a filled result cache adds no guard statements.
# 0.31 compiles scopes inline (149 -> 4): two revision witnesses and two batched field-visibility reads.
REBAC_TRACK_STATUS_QUERY_CEILING = 4
# 0.31 compiles scopes inline (43 -> 4): three revision witnesses and one batched field-visibility read.
REBAC_ROUND_QUERY_CEILING = 4
# 0.31 (43 -> 2): one revision witness and one batched field-visibility read beside the roster and its audit.
REBAC_ROUND_ROSTER_QUERY_CEILING = 2


def test_round_delete_preview_checks_collected_proposals_without_rechecking_them(
    campaign: ProposalCampaign,
) -> None:
    """Touched proposals project one refusal without a per-proposal round query loop."""

    query_counts = []
    for proposal_count in (1, 20):
        round = campaign.round()
        for index in range(proposal_count):
            campaign.admit(round, f"responder-{index}")
        with system_context(reason="tests.proposals.delete_preview.queries"):
            Proposal._base_manager.filter(round=round).update(statement="Retained commitment")
            DeletePreview.from_instance(round)  # Warm shared schema/ContentType caches.
            with CaptureQueriesContext(connection) as queries:
                preview = DeletePreview.from_instance(round)
        assert preview.has_blockers
        assert preview.refusals == ["Only an untouched draft proposal can be deleted."]
        query_counts.append(len(queries))
    assert query_counts[0] == query_counts[1], query_counts


def _list_statement_categories(queries, model, *, roster=False, projection=None, audits=None) -> Counter[str]:
    """Separate native list projections from the permission compiler's reads."""

    categories: Counter[str] = Counter()
    quote = connection.ops.quote_name
    row_prefix = f"SELECT {quote(model._meta.db_table)}.{quote(model._meta.pk.column)},"
    roster_prefix = f"SELECT {quote(Proposal._meta.db_table)}.{quote(Proposal._meta.pk.column)},"
    for query in queries:
        statement = query["sql"]
        sql = statement_body(statement)
        if statement_startswith(sql, row_prefix) or (
            projection and f" AS {quote(projection)} FROM {quote(model._meta.db_table)}" in sql
        ):
            category = "application"
        elif roster and statement_startswith(sql, roster_prefix):
            category = "roster"
        elif statement_startswith(sql, 'INSERT INTO "rebac_permissionauditevent"'):
            category = "bypass_audit"
        elif is_rebac_revision_read(statement):
            category = "schema_revision"
        elif statement_startswith(sql, "SELECT ") and sql.partition(",")[0].partition(" FROM ")[0].endswith(' AS "pk"'):
            # Candidate rows with their verdict: 0.31's batched held and field-visibility reads.
            category = "held_rows"
        else:
            pytest.fail(f"Unexpected statement in list projection: {statement}")
        categories[category] += 1
    assert categories["application"] == 1, categories
    assert categories["roster"] == int(roster), categories
    assert categories["bypass_audit"] == (int(roster) if audits is None else audits), categories
    return categories


def test_proposal_track_status_uses_one_application_select_and_constant_policy_reads(
    campaign: ProposalCampaign,
) -> None:
    c = campaign
    manager = c.person("facilitator")
    round = c.round()
    for index in range(50):
        c.admit(round, f"responder-{index}")

    def read(limit: int) -> list[Any]:
        return list(
            Proposal.objects.as_user(manager)
            .order_by("pk")
            .annotate(
                _track_status=Proposal.track_status_expression(manager),
            )[:limit]
        )

    with actor_context(manager):
        read(5)  # Warm schema/ContentType caches, never the row result.
        categories = []
        for limit in (5, 50):
            with CaptureQueriesContext(connection) as queries:
                rows = read(limit)
            assert len(rows) == limit
            assert all(row._track_status is None for row in rows)
            categories.append(_list_statement_categories(queries, Proposal))
        assert categories[0] == categories[1], categories
        assert categories[0].total() - 1 <= REBAC_TRACK_STATUS_QUERY_CEILING, categories


@pytest.mark.parametrize("roster", (False, True), ids=("capabilities", "roster"))
def test_round_lists_use_one_application_select_and_constant_policy_and_roster_reads(
    campaign: ProposalCampaign,
    roster: bool,
) -> None:
    c = campaign
    manager = c.person("facilitator")
    responder = c.person("responder")
    for _ in range(50):
        round = c.round(roster_visibility="named")
        c.admit(round, "responder")

    def read(limit: int, actor: Any, roster: bool) -> list[Any]:
        rows = Round.objects.as_user(actor).order_by("pk")
        if roster:
            rows = rows.annotate(**permission_annotations(Round, ("see_roster", "roster_status")))
            rows = rows.prefetch_related(Round.roster_prefetch())
        else:
            rows = rows.annotate(
                _can_open=Round.can_open_expression(actor),
                _can_admit=Round.can_admit_expression(actor),
            )
        result = list(rows[:limit])
        if roster:
            for row in result:
                held = held_permissions(row, ("see_roster", "roster_status"))
                entries = row.roster(permitted="see_roster" in held, status="roster_status" in held)
                assert [entry.user_id for entry in entries] == [responder.pk]
                assert entries[0].track_status is None
        else:
            assert all(row._can_open and row._can_admit for row in result)
        return result

    actor = responder if roster else manager
    with actor_context(actor):
        read(5, actor, roster)
        categories = []
        for limit in (5, 50):
            with CaptureQueriesContext(connection) as queries:
                rows = read(limit, actor, roster)
            assert len(rows) == limit
            categories.append(_list_statement_categories(queries, Round, roster=roster))
        assert categories[0] == categories[1], categories
        ceiling = REBAC_ROUND_ROSTER_QUERY_CEILING if roster else REBAC_ROUND_QUERY_CEILING
        assert categories[0].total() - 1 - 2 * roster <= ceiling, categories








def test_active_project_round_uses_live_targets_and_tracks(campaign: ProposalCampaign) -> None:
    c = campaign
    round = c.round()
    proposal = c.admit(round, "responder", track=True)
    manager = c.person("facilitator")
    with actor_context(manager), system_context(reason="tests.round.targets"):
        assert Round.objects.active_for_project(round.project).get().pk == round.pk
        assert Round.objects.active_for_project(proposal.track).get().pk == round.pk
        Round._base_manager.filter(pk=round.pk).update(status="canceled")
        assert not Round.objects.active_for_project(round.project).exists()




def test_answer_audience_choices_match_the_locked_verb(campaign: ProposalCampaign) -> None:
    c = campaign
    round = c.round()
    proposal = c.admit(round, "responder")
    answer = c.answer(proposal)
    responder, manager = c.person("responder"), c.person("facilitator")
    with actor_context(responder):
        row = as_actor(answer, responder)
        row.set_visibility("responder")
        assert row.allowed_visibility() == ["responder", "sealed"]
    with actor_context(manager):
        assert set(as_actor(answer, manager).allowed_visibility()) == {"round", "responder", "sealed"}


def test_task_audience_list_projection_has_constant_query_count(campaign: ProposalCampaign) -> None:
    c = campaign
    round = c.round()
    manager = c.person("project-owner")
    with system_context(reason="tests.task.audiences"):
        for index in range(50):
            Task.objects.create(project=round.project, title=f"Item {index}")
    def read(limit: int) -> list[Any]:
        return list(Task.objects.as_user(manager).annotate(**{
            f"allowed_{value}": Task.visibility_allowed_expression(manager, value)
            for value in Task.TaskVisibility.values
        }).order_by("pk")[:limit])
    with actor_context(manager):
        read(5)
        counts = []
        for limit in (5, 50):
            with CaptureQueriesContext(connection) as queries:
                rows = read(limit)
            assert len(rows) == limit
            counts.append(len(queries))
        # 0.31 compiles each verb's scope inline (61 -> 7): three witnesses, the row query,
        # two embedded-bypass audits at execution and one batched field-visibility read.
        assert counts == [4, 4], counts
