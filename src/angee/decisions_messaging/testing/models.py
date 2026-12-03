"""Historical imports for decision mail models in a composed test host."""

from django.apps import apps


def __getattr__(name: str):
    if name in {"DecisionNotice", "DigestNotice"}:
        return apps.get_model("decisions_messaging", name)
    raise AttributeError(name)
