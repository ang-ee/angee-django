"""Decision concern donors for knowledge contribution workflows."""

from django_compose.models import Composable
from rebac import system_context

from angee.base.fields.relations import RetainedGenericRelation
from angee.base.grants import release_grants


class Page(Composable, extends="knowledge.Page"):
    """Let contribution questions retain their destination page concern."""

    decision_records = RetainedGenericRelation(
        "decisions.DecisionRecord",
        related_query_name="contribution_destination",
    )

    class Meta:
        """This virtual reverse relation contributes no database column."""

        abstract = True


class WorkflowRun(Composable, extends="workflows.WorkflowRun"):
    """Own the lifetime of source-vault shares made by this run."""

    class Meta:
        abstract = True

    @property
    def contribution_grant_origin(self) -> str:
        return f"knowledge.contribution:{self.pk}"

    def release_contribution_grants(self) -> None:
        with system_context(reason="knowledge.contribution.end"):
            release_grants(self.contribution_grant_origin, origin="knowledge.contribution.end")
