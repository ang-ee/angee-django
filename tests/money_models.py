"""Concrete money targets for the shared cross-addon integration suite."""

from __future__ import annotations

from angee.money.models import Currency as AbstractCurrency
from angee.money.models import CurrencyRate as AbstractCurrencyRate
from angee.money.models import MoneyRole as AbstractMoneyRole


class MoneyRole(AbstractMoneyRole):
    """Native role anchor needed by actor-scoped rate reads."""

    class Meta(AbstractMoneyRole.Meta):
        abstract = False
        managed = False
        app_label = "money"
        rebac_resource_type = "money/role"


class Currency(AbstractCurrency):
    """Concrete currency — the ``money.Currency`` target ``MoneyField`` validates."""

    class Meta(AbstractCurrency.Meta):
        """Django model options for the canonical test currency."""

        abstract = False
        app_label = "money"
        db_table = "test_money_currency"
        rebac_resource_type = "money/currency"


class CurrencyRate(AbstractCurrencyRate):
    """Concrete dated exchange rate used by the conversion tests."""

    class Meta(AbstractCurrencyRate.Meta):
        """Django model options for the canonical test currency rate."""

        abstract = False
        app_label = "money"
        db_table = "test_money_rate"
        rebac_resource_type = "money/rate"
