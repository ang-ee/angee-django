"""Ledger moves preserve target identity and refuse inconsistent aliases atomically."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from django.apps import apps
from django.db import connection
from rebac import system_context

from angee.resources.models import move_seed_ledger

pytestmark = pytest.mark.django_db

Resource = apps.get_model("resources", "Resource")

SOURCE = "test.previous"
DESTINATION = "test.current"


def _ledger(addon: str, xref: str, target_id: str = "test_id", target_model: str = "iam.User") -> Any:
    return Resource.objects.create(
        source_addon=addon,
        source_path="resources/demo/test.yaml",
        tier=Resource.Tier.DEMO,
        xref=xref,
        target_model=target_model,
        target_id=target_id,
        content_hash="test_hash",
    )


def _move(*, allow_same_target: bool) -> None:
    move_seed_ledger(
        apps,
        SimpleNamespace(connection=connection),
        xrefs=("legacy", "current", "shared"),
        from_addon=SOURCE,
        to_addon=DESTINATION,
        allow_same_target=allow_same_target,
    )


def test_move_preserves_recorded_targets_and_existing_matching_aliases() -> None:
    with system_context(reason="test ledger rehoming"):
        legacy = _ledger(SOURCE, "legacy")
        current = _ledger(DESTINATION, "current")
        source_alias = _ledger(SOURCE, "shared")
        dest_alias = _ledger(DESTINATION, "shared")

        _move(allow_same_target=True)
        _move(allow_same_target=True)

        assert dict(Resource.objects.filter(pk__in=(legacy.pk, current.pk, source_alias.pk, dest_alias.pk))
                    .values_list("pk", "source_addon")) == {
            legacy.pk: DESTINATION,
            current.pk: DESTINATION,
            source_alias.pk: SOURCE,
            dest_alias.pk: DESTINATION,
        }
        legacy.refresh_from_db()
        assert legacy.target_id == "test_id"
        assert legacy.target_model == "iam.User"
        assert legacy.content_hash == "test_hash"


@pytest.mark.parametrize(("allow_same_target", "source_id", "dest_id", "dest_model"), [
    (False, "test_id", "test_id", "iam.User"),
    (True, "test_id", "other_id", "iam.User"),
    (True, "test_id", "test_id", "iam.Group"),
    (True, "", "", "iam.User"),
])
def test_ledger_conflict_aborts_before_moving_other_xrefs(
    allow_same_target: bool, source_id: str, dest_id: str, dest_model: str,
) -> None:
    with system_context(reason="test conflicting ledger migration"):
        legacy = _ledger(SOURCE, "legacy")
        _ledger(SOURCE, "shared", target_id=source_id)
        _ledger(DESTINATION, "shared", target_id=dest_id, target_model=dest_model)

        with pytest.raises(RuntimeError, match=r"Both test\.previous and test\.current own shared"):
            _move(allow_same_target=allow_same_target)

        legacy.refresh_from_db()
        assert legacy.source_addon == SOURCE
