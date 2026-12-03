"""Contribute decision attention through GraphQL's generic resource hook."""

from typing import Any

from django.apps import apps
from django.db import models
from rebac.relation_loading import relation_actor


def resource_filters(model: type[models.Model]) -> dict[str, Any]:
    """Every model resource can filter attention, with no model declaration.

    ``has_open_decisions`` is the record's: some question about it is open.
    ``waits_on_me`` is the reader's: one of those questions is theirs to answer.
    """
    decisions = apps.get_model("decisions", "Decision").objects

    def waits_on_me(queryset: models.QuerySet[Any]) -> Any:
        return decisions.waiting_expression(queryset, relation_actor(queryset))

    return {"has_open_decisions": decisions.attention_expression, "waits_on_me": waits_on_me}
