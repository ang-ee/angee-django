"""Decision concern donors for knowledge contribution workflows."""

from django_compose.models import Composable

from angee.base.fields.relations import RetainedGenericRelation


class Page(Composable, extends="knowledge.Page"):
    """Let contribution questions retain their destination page concern."""

    decision_records = RetainedGenericRelation(
        "decisions.DecisionRecord",
        related_query_name="contribution_destination",
    )

    class Meta:
        """This virtual reverse relation contributes no database column."""

        abstract = True
