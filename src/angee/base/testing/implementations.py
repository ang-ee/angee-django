"""Deterministic implementation choices for field and schema tests."""

from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction
from pydantic import BaseModel, Field
from rebac import system_context

from angee.base.implementations import ImplBase
from angee.base.testing.tables import store_column


class BaseImplementation(ImplBase):
    registry_setting = "ANGEE_TEST_IMPLS"
    key = "base"
    label = "Base"
    category = "demo"
    defaults = {
        "authorize_endpoint": "https://base/authorize",
        "token_endpoint": "https://base/token",
    }


class ScalarConfig(BaseModel):
    endpoint: str = Field(default="https://example.test", description="Service endpoint.")
    retries: int


class TypedImplementation(BaseImplementation):
    key = "typed"
    config_model = ScalarConfig


def assert_selector_repair(row: Any, selector: str) -> None:
    """A retired key survives renames, can be repaired once, then is create-only."""

    model = type(row)
    field = model._meta.get_field(selector)
    first = getattr(row, field.attname)
    others = [key for key in field.registered_keys() if key != first]
    store_column(model, row.pk, field.column, "retired")
    with system_context(reason="test.impl.repair.each"):
        renamed = model._base_manager.get(pk=row.pk)
        renamed.display_name = "Renamed"
        renamed.save()
        repaired = model._base_manager.get(pk=row.pk)
        assert getattr(repaired, field.attname) == "retired"
        setattr(repaired, field.attname, first)
        repaired.save()
        assert model._base_manager.values_list(field.attname, flat=True).get(pk=row.pk) == first
        again = model._base_manager.get(pk=row.pk)
        setattr(again, field.attname, others[0] if others else "retired")
        with pytest.raises(ValidationError), transaction.atomic():
            again.save()
    assert model._base_manager.values_list(field.attname, flat=True).get(pk=row.pk) == first
