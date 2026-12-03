"""Native registration for MoneyField declaration probes."""

from django.apps import AppConfig


class MoneyTestConfig(AppConfig):
    name = "angee.money.tests"
    label = "money_test_probes"
    requires_apps = ("angee.money",)
