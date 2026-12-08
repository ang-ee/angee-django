"""One outbound dispatch path; the row reserves it, MessageManager owns claims, retries and settlement.

Dispatch recovery is at-most-once after a committed effect claim: an expired
claim never blindly republishes. Native transient integration refusals promise
non-acceptance and can retry. Lost settlements and ambiguous acknowledgements
require an operator decision or a transport that declares safe reconciliation.
Advisory task locks reduce contention; the persisted row fence is authoritative.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
from typing import Any

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction
from django.views.decorators.debug import sensitive_variables
from rebac import system_context

from angee.base.implementations import ImplBase
from angee.base.locks import record_lock_key, task_lock
from angee.integrate.errors import IntegrationError, safe_integration_failure
from angee.jobs.enqueue import celery_app, enqueue_task
from angee.messaging.backends import DeliveryOutcome, DeliveryUncertain
from angee.messaging.constants import DELIVER_MESSAGE_TASK, DELIVERY_TASK_EXPIRES
from angee.provenance.evidence import EvidenceReference

logger = logging.getLogger(__name__)


class DeliveryDeferred(Exception):
    """The owner's admission is busy; native queue recovery may try it again."""


class ConfirmedDeliveryAbsent(Exception):
    """Reconciliation confirmed absence and already settled denied or deferred admission."""

    def __init__(self, status: str) -> None:
        self.status = status


@dataclass(frozen=True, slots=True)
class DeliveryAdmissionRef:
    """A declared policy and the stable argument retained for each fresh send."""

    key: str
    subject: EvidenceReference
    context: Mapping[str, Any]

    def stored(self) -> dict[str, Any]:
        """Serialize the canonical subject and the admission owner's own context."""
        if self.subject.pointer:
            raise ValidationError("Delivery admission requires a whole subject record.")
        return {"subject": self.subject.model_dump(mode="json"), "context": dict(self.context)}


class DeliveryAdmission(ImplBase):
    """A declared send policy, selected once on a native Message.

    ``admit`` runs inside the claim transaction before Messaging locks the
    Message. Acquire domain locks in the same order as the producing owner,
    then recheck the current fact revision, readiness and actual recipient.
    Return to permit a fresh effect, raise DeliveryDeferred for temporary
    contention, or raise PermissionDenied/ValidationError to supersede it.
    The durable subject and arguments are on ``message.delivery_admission_ref``.
    """

    registry_setting = "ANGEE_MESSAGING_DELIVERY_ADMISSION_CLASSES"
    key = "unguarded"
    label = "Unguarded delivery"

    @classmethod
    def admit(cls, message: Any, context: Mapping[str, Any]) -> None:
        """The default envelope has no opt-in product admission policy."""


def queue_message_delivery(message: Any) -> bool:
    """Submit the row's reserved delivery envelope to the prefork queue on commit.

    ``Message.reserve_delivery`` decides eligibility and stamps the dispatch
    lease; this dispatch only publishes identifiers through ``enqueue_task``.
    """

    with transaction.atomic():
        row = message.reserve_delivery()
        if row is None:
            return False
        # The shared prefork worker consumes Celery's configured default queue.
        # Threads-pool queue workers cannot enforce the claim lease's time limits,
        # so an explicit queue overrides any route to them.
        enqueue_task(
            DELIVER_MESSAGE_TASK,
            kwargs={"model_label": row._meta.label_lower, "pk": row.pk, "external_id": row.external_id},
            queue=celery_app.conf.task_default_queue, expires=DELIVERY_TASK_EXPIRES, robust=True,
        )
    return True


def _record_failed_delivery(
    model: Any, pk: Any, *, token: str, claim: Any, error: Exception, fresh_claim: bool,
) -> str:
    """Record ``error`` as the delivery's settlement; called outside any handler of it.

    A transport's exception can quote the mail (a server's reply echoing a recipient, a line or a
    link), so it never leaves the delivery task: when recording the settlement fails as well, that
    failure is raised on its own, with no context, and the transport's error is logged by its type
    and its cause's type alone. Without that second failure nothing is logged here.
    """

    try:
        return model.objects.record_delivery(pk, token=token, claim=claim, error=error, fresh_claim=fresh_claim)
    except Exception as settlement:
        failed = settlement
    kinds = type(error).__name__ + (f" ({type(error.__cause__).__name__})" if error.__cause__ is not None else "")
    logger.error(
        "Recording a failed delivery failed (%s); the delivery had failed with %s.", type(failed).__name__, kinds,
    )
    raise failed from None


# The worker's path to the transport holds the message, its parts and the built email, the
# transport library's own frames included: an error report (DEBUG off) hides every local from here down.
@sensitive_variables()
def run_message_delivery(model_label: str, pk: Any, external_id: str) -> dict[str, Any]:
    """Publish under the message lock and the transport's declared delivery lock.

    The transport channel's integration admits the send first
    (``Integration.require_discovery_ready``): while its connection discovery is
    pending the delivery is deferred as lock contention is, spending no attempt,
    and a discovery that failed fails it with the discovery's own message. A
    channel that rediscovers may hold a grant its discovery has not confirmed.
    """

    model = apps.get_model(model_label)
    lock_key = record_lock_key(model_label, pk, "deliver")
    with system_context(reason="messaging.delivery.run"), task_lock(lock_key) as acquired:
        if not acquired:
            return {"ok": True, "skipped": True, "reason": "delivery-already-running"}
        candidate = model.objects.including_trashed().sudo(reason="messaging.delivery.candidate").filter(
            pk=pk, external_id=external_id, status__in=("queued", "uncertain"),
        ).first()
        skipped = {"ok": True, "skipped": True, "reason": "missing-or-stale-or-held"}
        if candidate is None:
            return skipped
        reconcile = candidate.status == "uncertain"
        if candidate.delivery_held or candidate.delivery_blocked:
            return skipped

        def claim() -> Any:
            return model.objects.claim_delivery(pk, token=external_id, reconcile=reconcile)

        skipped = {"ok": True, "delivered": False, "status": "uncertain"} if reconcile else skipped
        backend: Any = None
        reconciling = candidate.delivery_needs_reconciliation
        try:
            refusal: Exception | None = None
            try:
                channel = candidate.transport_channel(reason="messaging.delivery.channel")
                backend = channel.backend
            except Exception as error:
                # Backend construction precedes any possible provider effect.
                refusal = (
                    DeliveryUncertain("The prior delivery still needs reconciliation.") if reconciling
                    else IntegrationError(safe_integration_failure(error).message)
                )
            if refusal is not None:
                message = claim()
                if message is None:
                    return skipped
                result = _record_failed_delivery(
                    model, pk, token=external_id, claim=message.delivery_claim,
                    error=refusal, fresh_claim=not reconciling,
                )
                return {"ok": False, "delivered": False, "status": result}
            unready: IntegrationError | None = None
            try:
                channel.require_discovery_ready()
            except IntegrationError as refusal:
                unready = refusal
            with ExitStack() as contexts:
                try:
                    # A pending discovery holds the send back as a held delivery lock does.
                    locked = unready is None and contexts.enter_context(backend.delivery_lock())
                except Exception as error:
                    logger.warning("Delivery lock unavailable (%s).", type(error).__name__)
                    locked = False
                if locked:
                    try:
                        # Asked again under the lock on the channel as stored now: a secret
                        # re-entered while the send waited for the lock holds it back.
                        channel.require_stored_discovery_ready()
                    except IntegrationError as refusal:
                        unready, locked = refusal, False
                # Commit the permission/effect fence only after transport preparation.
                message = claim()
                if message is None:
                    return skipped
                if message.channel_id != candidate.channel_id:
                    unready, locked = None, False
                reconciling = message.delivery_needs_reconciliation
                if unready is not None and not unready.transient:
                    result = model.objects.record_delivery(
                        pk, token=external_id, claim=message.delivery_claim, error=unready, fresh_claim=not reconciling,
                    )
                elif not locked:
                    result = model.objects.record_delivery(
                        pk, token=external_id, claim=message.delivery_claim,
                        error=(DeliveryUncertain("The prior delivery still needs reconciliation.")
                               if reconciling else None),
                        contention=not reconciling, fresh_claim=not reconciling,
                    )
                else:
                    failure: Exception | None = None
                    try:
                        if message.delivery_admission_ref is None or (
                            reconciling and channel.can_reconcile_delivery()
                        ):
                            # Lookup may settle an earlier effect. The reconciliation owner
                            # admits a fresh effect itself after confirming absence.
                            outcome = backend.deliver(message)
                        else:
                            outcome = backend.deliver_guarded(
                                message, before_send=partial(model.objects.require_fresh_delivery_effect, message),
                            )
                        if outcome is False:
                            outcome = DeliveryOutcome(accepted=False)
                        if not isinstance(outcome, DeliveryOutcome):
                            raise TypeError("ChannelBackend.deliver must return DeliveryOutcome.")
                    except ConfirmedDeliveryAbsent as settled:
                        result = settled.status
                        return {"ok": result != "failed", "delivered": False, "status": result}
                    except Exception as error:
                        failure = error
                    if failure is not None:
                        result = _record_failed_delivery(
                            model, pk, token=external_id, claim=message.delivery_claim,
                            error=failure, fresh_claim=not message.delivery_needs_reconciliation,
                        )
                    else:
                        result = model.objects.record_delivery(
                            pk, token=external_id, claim=message.delivery_claim, outcome=outcome,
                            fresh_claim=not message.delivery_needs_reconciliation,
                        )
        finally:
            if backend is not None:
                try:
                    backend.close()
                except Exception as error:
                    logger.warning("Closing delivery transport failed (%s).", type(error).__name__)
        return {"ok": result != "failed", "delivered": result == "sent", "status": result}
