"""A tree's lineage path is written only by the hierarchy, never supplied by a caller."""

import pytest
from django.core.exceptions import ValidationError
from rebac import system_context

from .models import TreeNode

pytestmark = pytest.mark.django_db


def test_a_saved_rows_path_cannot_be_rewritten_even_in_system_scope() -> None:
    with system_context(reason="test.hierarchy.path"):
        a = TreeNode.objects.create(name="A")
        b = TreeNode.objects.create(name="B")
        old = b.path
        b.path = a.path + old.lstrip("/")
        with pytest.raises(ValidationError):
            b.save()
        b.refresh_from_db()
    assert (b.parent_id, b.path) == (None, old)


@pytest.mark.parametrize("write", ["save", "bulk_create"])
def test_an_insert_cannot_supply_a_path(write: str) -> None:
    row = TreeNode(name="Forged", path="/unauthorized/")
    with system_context(reason="test.hierarchy.path"), pytest.raises(ValidationError):
        if write == "save":
            row.save()
        else:
            TreeNode.objects.bulk_create([row])
    assert not TreeNode._base_manager.filter(name="Forged").exists()
