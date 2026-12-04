"""Decision concern donors owned by the knowledge workflow adapter."""

from django_compose.models import Composable

from angee.base.fields.relations import RetainedGenericRelation


class Page(Composable, extends="knowledge.Page"):
    """Let contribution questions retain their destination page concern."""

    contribution_decisions = RetainedGenericRelation(
        "decisions.DecisionRecord",
        related_query_name="contribution_destination",
    )

    class Meta:
        """This virtual reverse relation contributes no database column."""

        abstract = True
