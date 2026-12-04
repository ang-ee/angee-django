"""The decision addon's model, transition and evidence contracts."""

from django.apps import apps
from django.db.models import Manager, QuerySet
from pydantic import BaseModel

from angee.base.models.derived import DerivedFrom
from angee.decisions.contracts import DecisionFact, DecisionRecordReference, DecisionRequest
from angee.provenance.evidence import EvidenceFact, EvidenceReference


def test_decision_models_and_verbs() -> None:
    decision = apps.get_model("decisions", "Decision")
    concern = apps.get_model("decisions", "DecisionRecord")
    registered = set(apps.get_app_config("decisions").get_models())
    assert registered == {decision, concern}

    verbs = {}
    for model in registered:
        manager = model._default_manager
        for kind, cls, base in (
            ("manager", type(manager), Manager),
            ("queryset", type(manager.all()), QuerySet),
        ):
            public = {
                name
                for owner in cls.__mro__
                if owner.__module__.startswith("angee.decisions.") and issubclass(owner, base)
                for name, member in vars(owner).items()
                if not name.startswith("_") and (callable(member) or isinstance(member, (classmethod, staticmethod)))
            }
            if public:
                verbs[f"{model.__name__}.{kind}"] = public

    assert verbs == {
        "Decision.manager": {"ask", "remind_due", "supersede"},
        "Decision.queryset": {
            "administrators", "attention_expression", "deciders", "for_administrator", "for_records",
            "for_records_filter", "held_by_requesting_records_filter", "open", "open_expression", "open_for",
            "overdue", "overdue_expression", "put_to", "waiting_expression", "waiting_on",
        },
    }
    for verb in ("decide", "remind", "replacement_request", "withdraw"):
        assert callable(getattr(decision, verb, None)), verb


def test_decision_evidence_uses_shared_references_and_derived_records() -> None:
    decision = apps.get_model("decisions", "Decision")
    concern = apps.get_model("decisions", "DecisionRecord")
    assert issubclass(DecisionFact, EvidenceFact)
    assert issubclass(DecisionRecordReference, EvidenceReference)
    assert issubclass(DecisionRequest, BaseModel)
    assert issubclass(concern, DerivedFrom)
    assert decision._meta.get_field("records").related_model is concern
    assert next(index.fields for index in concern._meta.indexes if index.name == "decisions_record_target") == [
        "content_type",
        "object_id",
    ]
