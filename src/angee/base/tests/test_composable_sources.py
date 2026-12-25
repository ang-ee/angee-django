"""Angee's role factory uses native composition declarations."""

from django_compose.models import Composable

from angee.base.models.roles import role_anchor


def test_role_anchor_declares_native_concrete_keyword() -> None:
    anchor = role_anchor("declaration_test/role", name="DeclarationTestRole", module=__name__)
    assert issubclass(anchor, Composable)
    assert anchor.__dict__["compose_concrete"] is True
    assert "runtime" not in anchor.__dict__
    assert anchor._meta.abstract and not anchor._meta.managed
    assert anchor._meta.rebac_resource_type == "declaration_test/role"
