"""MoneyField declarations using the native emitted Currency model."""

from django.db import models

from angee.money.fields import MoneyField


class MoneyOrder(models.Model):
    """A parent document owning the currency for its lines (one-hop path)."""

    currency = models.ForeignKey("money.Currency", on_delete=models.CASCADE)

    class Meta:
        """Register under the ``money`` app label."""

        app_label = "money"


class MoneyDocument(models.Model):
    """A document whose amount is denominated by a sibling ``currency`` FK."""

    currency = models.ForeignKey("money.Currency", on_delete=models.CASCADE)
    amount = MoneyField(currency_field="currency")

    class Meta:
        """Register under the ``money`` app label."""

        app_label = "money"


class MoneyLine(models.Model):
    """A line whose price currency lives one hop away on its ``order``."""

    order = models.ForeignKey(MoneyOrder, on_delete=models.CASCADE)
    price = MoneyField(currency_field="order.currency")

    class Meta:
        """Register under the ``money`` app label."""

        app_label = "money"


class MoneyStatement(models.Model):
    """A statement whose currency lives one hop away through a OneToOne parent link.

    ``order`` is a ``OneToOneField`` (a legitimate parent link), so the one-hop
    ``order.currency`` path must resolve — a ``OneToOneField`` is a foreign-key
    subclass, not a non-relation.
    """

    order = models.OneToOneField(MoneyOrder, on_delete=models.CASCADE)
    total = MoneyField(currency_field="order.currency")

    class Meta:
        """Register under the ``money`` app label."""

        app_label = "money"
