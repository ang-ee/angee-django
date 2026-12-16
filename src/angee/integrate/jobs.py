"""Bridge delivery evidence across the installed concrete tables."""

from datetime import datetime, timedelta

from django.db.models import Q
from django.db.models.fields.json import KT

from angee.integrate import registry
from angee.integrate.models import Bridge, Integration
from angee.integrate.scheduler import stale_cutoff
from angee.jobs.inflight import SAMPLE_LIMIT, Evidence, occurrence
from angee.jobs.kinds import JobKind

_BULK = frozenset({JobKind.BULK})
_LIMIT = 1000


def inflight(*, now: datetime, since: datetime | None) -> list[Evidence]:
    """Resending refreshes updated_at but leaves the original queue occurrence in force."""
    stage = Bridge.SyncStage
    selected = Q(sync_stage__in=(stage.QUEUED, stage.DISCOVERING, stage.SYNCING)) | Q(
        sync_stage=stage.FAILED, updated_at__gte=now - timedelta(hours=1)
    )
    stale_before = stale_cutoff(now)
    queued = syncing = stale = failed = before = 0
    oldest = None
    unknown = False
    queued_ids: list[tuple[str, str]] = []
    before_ids: list[tuple[str, str]] = []
    syncing_ids: list[tuple[str, str]] = []
    for model in registry.models_with(base=Bridge):
        # Match of_concrete_type by natural key. get_for_model can issue reads and
        # even create a missing ContentType on a cold cache.
        meta = model._meta
        rows = (
            model._base_manager.filter(
                selected, concrete_type__app_label=meta.app_label, concrete_type__model=meta.model_name
            )
            .order_by("pk")
            .values_list("pk", "sync_stage", "sync_run_id", KT("sync_progress__queued_at"), "updated_at")
        )
        for index, (pk, state, run_id, token, updated) in enumerate(rows[: _LIMIT + 1]):
            if index == _LIMIT:
                return [Evidence("bridges.limit", _BULK, None)]
            if state == stage.FAILED:
                failed += 1
                continue
            if state in (stage.QUEUED, stage.SYNCING) and run_id is None and updated <= stale_before:
                stale += 1
            if state != stage.QUEUED:
                syncing += 1
                if len(syncing_ids) < SAMPLE_LIMIT:
                    syncing_ids.append((Integration.public_id_from_pk(pk), model.public_id_from_pk(pk)))
                continue
            queued += 1
            pair = (Integration.public_id_from_pk(pk), model.public_id_from_pk(pk))
            if len(queued_ids) < SAMPLE_LIMIT:
                queued_ids.append(pair)
            stamp = occurrence(token)
            if stamp is None:
                unknown = True
                continue
            if oldest is None or stamp < oldest:
                oldest = stamp
            if since is not None and stamp <= since:
                before += 1
                if len(before_ids) < SAMPLE_LIMIT:
                    before_ids.append(pair)

    evidence = [
        Evidence("bridges.queued", _BULK, queued, oldest, blocks=frozenset({"quiesced"}), sample=tuple(queued_ids)),
        Evidence("bridges.syncing", _BULK, syncing, blocks=frozenset({"quiesced"}), sample=tuple(syncing_ids)),
        Evidence(
            "bridges.stale",
            _BULK,
            stale,
            recovery_behind=True,
            note=f"unclaimed for {(now - stale_before).total_seconds():g} s or longer",
        ),
        Evidence("bridges.failed_recent", _BULK, failed),
    ]
    if since is not None:
        evidence.append(
            Evidence(
                "bridges.queued_before_switch",
                _BULK,
                None if unknown else before,
                oldest if before else None,
                blocks=frozenset({"drained"}),
                sample=tuple(before_ids),
            )
        )
    return evidence
