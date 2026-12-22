"""What account and task merges do to the rounds and responses that name them."""

from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from rebac import actor_context, system_context

from angee.iam.testing import create_platform_admin
from angee.proposals.testing.campaign import ProposalCampaign
from angee.proposals.testing.campaign import campaign as campaign
from angee.proposals.testing.campaign import campaign_schema as campaign_schema

Round = apps.get_model("proposals", "Round")
Task = apps.get_model("projects", "Task")


def merge(kept: Any, merged: Any) -> Any:
    """Fold ``merged`` into ``kept`` as a platform administrator."""

    admin = create_platform_admin(f"merge-admin-{kept.pk}")
    with actor_context(admin):
        return type(kept)._base_manager.get(pk=kept.pk).with_actor(admin).merge(records=[merged.public_id])


def test_an_account_merge_refuses_while_the_merged_account_facilitates_a_round(campaign: ProposalCampaign) -> None:
    """Facilitation moves only through its transfer owner, which no merge re-runs; the round keeps its facilitator."""

    round = campaign.open(campaign.round())
    facilitator = campaign.person("facilitator")

    with pytest.raises(ValidationError, match="still refer to it"):
        merge(campaign.person("kept"), facilitator)

    assert Round._base_manager.get(pk=round.pk).facilitator_id == facilitator.pk


def test_an_account_merge_refuses_while_the_merged_account_responds_to_a_round(campaign: ProposalCampaign) -> None:
    """A response's responder answers to the round's exclusion and one-response rules, which no merge re-runs."""

    round = campaign.open(campaign.round())
    campaign.admit(round, "responder")

    with pytest.raises(ValidationError, match="still refer to it"):
        merge(campaign.person("kept"), campaign.person("responder"))


def test_a_task_merge_refuses_while_a_round_names_the_merged_task(campaign: ProposalCampaign) -> None:
    """A round reviews the task it was opened for; whether it follows the task's merge is undecided."""

    round = campaign.round(target_kind="task")
    with system_context(reason="tests.proposals.merge.task"):
        kept = Task.objects.create(project_id=round.task.project_id, title="Kept")

    with pytest.raises(ValidationError, match="still refer to it"):
        merge(kept, round.task)
