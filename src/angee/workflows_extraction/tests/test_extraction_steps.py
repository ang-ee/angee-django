"""Extraction steps through the IO runner and domain inference seams."""

from __future__ import annotations

import hashlib
import io
import json
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pypdfium2 as pdfium
import pytest
import yaml
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from PIL import Image
from pydantic_ai.exceptions import ModelHTTPError
from rebac import actor_context, system_context

from angee.agents.backends import InferenceDiagnostic, TransientInferenceError
from angee.base.schemas.forms import relation_positions
from angee.extraction.acquisition import (
    AcquisitionFailure,
    ExtractionConfig,
    PageCarrier,
    PartCarrier,
    PreparedDocument,
    RecognitionOutput,
    SourceSnapshot,
    prepare_pages,
)
from angee.extraction.contracts import (
    DocumentPart,
    ExtractionPartKind,
    MappingResult,
    PipelineError,
    RecognitionResult,
    Result,
)
from angee.extraction.inference import derive_text_claims, map_parts
from angee.extraction.testing.fixtures import evidence as evidence
from angee.extraction.testing.profiles import NotesProfile
from angee.integrate.testing.records import make_integration
from angee.storage.testing import drive as drive
from angee.workflows.definition import Definition
from angee.workflows.maps import MapItem
from angee.workflows.runner import runner
from angee.workflows.steps import RetryPolicy
from angee.workflows.testing.drivers import load_workflow, run_until
from angee.workflows_extraction.steps import (
    InferEvidenceOutput,
    InferEvidenceStep,
    PreparePagesStep,
    ProcessEvidenceInput,
    ProcessEvidenceStep,
    RecognizePageStep,
)
from angee.workflows_extraction.testing.profiles import TextProfile as TextProfile

Extraction = apps.get_model("extraction", "Extraction")
File = apps.get_model("storage", "File")
InferenceModel = apps.get_model("agents", "InferenceModel")
InferenceProvider = apps.get_model("agents", "InferenceProvider")
MimeType = apps.get_model("storage", "MimeType")
StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRecord = apps.get_model("workflows", "StepRecord")
StepRun = apps.get_model("workflows", "StepRun")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

pytestmark = pytest.mark.django_db(transaction=True)

SCHEMA = {
    "$id": "urn:test:step-evidence",
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
}


@pytest.mark.parametrize("config", [
    {"profile": "none", "schema": SCHEMA},
    {"profile": "missing_profile", "schema": SCHEMA},
    {"profile": "step_text", "schema": {}},
    {"profile": "step_text", "schema": SCHEMA, "profile_config": {"unknown": True}},
])
def test_publication_rejects_invalid_extraction_declarations(config):
    with pytest.raises(ValidationError):
        ProcessEvidenceStep.parse_config(config)


class DeterministicExtraction:
    """Retained test text without network calls."""

    recognized = False
    fail = False
    key = "deterministic"
    calls: list[str] = []

    def prepare(self, files, message_parts, *, profile, config, actor, heartbeat):
        self.calls.append("prepare")
        heartbeat()
        file, text = files[0], "Retained note"
        part = DocumentPart(
            0,
            0,
            "text/plain",
            ExtractionPartKind.RECOGNIZED_TEXT if type(self).recognized else ExtractionPartKind.NATIVE_TEXT,
            text,
            "test",
            hashlib.sha256(text.encode()).hexdigest(),
        )
        return PreparedDocument(
            sources=[
                SourceSnapshot(
                    kind="file", public_id=str(file.sqid), content_hash=file.content_hash, mime_type="text/plain"
                )
            ],
            pages=[PageCarrier(source_position=0, page_position=0)],
            parts=[PartCarrier.retain(part, actor=actor, drive_id=str(file.drive.sqid))[0]],
        )

    def recognize(self, page, file, model, *, config):
        self.calls.append("recognize")
        return RecognitionResult("Retained note", provider_metadata={"provider": self.key})

    def infer(self, parts, schema, model, *, config, instructions):
        self.calls.append("infer")
        assert instructions == "Interpret the retained notes."
        if type(self).fail:
            raise PipelineError(
                "Private provider detail.", stage="mapping_request", code="provider_failure",
                diagnostic=InferenceDiagnostic.CONTEXT_LIMIT,
            )
        value = {"text": "Retained note"}
        return MappingResult(value, derive_text_claims(value, parts), {"provider": self.key})


@pytest.fixture
def step_evidence(execution, drive, monkeypatch):
    actor, _sent = execution
    DeterministicExtraction.calls = []
    DeterministicExtraction.recognized = False
    DeterministicExtraction.fail = False
    from angee.extraction.managers import ExtractionManager
    from angee.workflows_extraction import steps as step_module
    def prepare(_manager, *args, **kwargs):
        return DeterministicExtraction().prepare(*args, **kwargs)

    def recognize(page, file, model, *, config):
        return DeterministicExtraction().recognize(page, file, model, config=config)

    def infer(parts, schema, model, *, config, instructions):
        return DeterministicExtraction().infer(parts, schema, model, config=config, instructions=instructions)

    monkeypatch.setattr(ExtractionManager, "prepare_pages", prepare)
    monkeypatch.setattr(step_module, "recognize_page", recognize)
    monkeypatch.setattr(step_module, "map_parts", infer)
    monkeypatch.setattr(TextProfile, "mapping_instructions", lambda self, *, config: "Interpret the retained notes.")
    provider = make_integration("extraction-test", model=InferenceProvider, backend_class="manual", name="Test")
    with actor_context(actor):
        with system_context(reason="fixtures.load"):
            InferenceModel.objects.create(provider=provider, name="deterministic", model_use="multimodal")
        file, _created = File.objects.ingest_bytes(b"Retained note", filename="note.txt", drive_id=str(drive.sqid))
    return actor, file


def execute(step, value, actor, *, config=None):
    node = {"step": step.key}
    config = dict(config or {})
    if step is PreparePagesStep:
        DeterministicExtraction.recognized = config.pop("recognized", False)
    if step is InferEvidenceStep:
        DeterministicExtraction.fail = config.pop("fail", False)
    if step.config_model is not None:
        node["config"] = (
            {"schema": SCHEMA, "profile": TextProfile.key} if step is ProcessEvidenceStep else {}
        )
        if step is PreparePagesStep:
            node["config"]["profile"] = TextProfile.key
        node["config"].update(config)
    workflow = load_workflow(
        {"nodes": {"entry": node}, "results": [{"from": "entry"}]}, key=f"test_{step.key}", actor=actor
    )
    run = WorkflowRun.objects.start(workflow, actor=actor, input=value)
    run_until(run)
    return WorkflowRun.system_queryset().get(pk=run.pk)


def prepare_and_process(actor, file, *, profile_config=None, recognized=False, with_model=True):
    source = {
        "files": [str(file.sqid)],
        "target_model": "storage.File",
        "target_id": str(file.sqid),
    }
    prepared = execute(PreparePagesStep, source, actor, config={"recognized": recognized})
    assert prepared.status == "succeeded", list(StepAttempt.system_queryset().values_list("error", flat=True))
    return execute(
        ProcessEvidenceStep,
        {
            "prepared": prepared.output["prepared"],
            "recognition": [],
            "target_model": source["target_model"],
            "target_id": source["target_id"],
            "model_id": str(InferenceModel.system_queryset().get().sqid) if with_model else None,
            "recognition_model_id": str(InferenceModel.system_queryset().get().sqid)
            if recognized
            else None,
        },
        actor,
        config={"profile_config": profile_config or {}},
    )


def test_preparation_runs_once_and_retains_native_evidence(step_evidence):
    actor, file = step_evidence
    run = prepare_and_process(actor, file)
    assert run.status == "succeeded", list(StepAttempt.system_queryset().values_list("error", flat=True))
    assert run.outcome == "processed"
    row = Extraction.system_queryset().get(sqid=run.output["extraction_id"])
    assert row.result == {"text": "Retained note"}
    with actor_context(actor):
        assert row.sources.count() == row.pages.count() == row.parts.count() == 1
        retained = (row, *row.sources.all(), *row.pages.all(), *row.parts.all())
        assert row.lineage.parent == file.parent
        assert all(record.parent == file.parent for record in retained)
        reader = get_user_model().objects.create_user(username="file-only-reader")
        file.with_actor(actor).grant_record_access("viewer", reader)
    assert file.with_actor(reader).has_access("read")
    assert all(not record.with_actor(reader).has_access("read") for record in retained)
    assert DeterministicExtraction.calls == ["prepare"]
    assert StepRecord.system_queryset().filter(step_run__run=run).count() == 1


def test_workflow_reader_cannot_obtain_document_text_from_step_rows(step_evidence):
    actor, file = step_evidence
    processed = prepare_and_process(actor, file)
    reader = get_user_model().objects.create_user(username="workflow-reader")
    assert not file.with_actor(reader).has_access("read")
    runs = list(WorkflowRun.system_queryset().all())
    for run in runs:
        run.version.workflow.with_actor(actor).grant_record_access("viewer", reader)
    with actor_context(reader):
        assert WorkflowRun.objects.filter(pk=processed.pk).exists()
        assert StepRun.objects.count() == 2
        retained = [
            list(StepRun.objects.values("input", "output", "state", "wait_reason")),
            [{"error": attempt.error, "stacktrace": attempt.stacktrace} for attempt in StepAttempt.objects.all()],
            [{"input": row.input, "output": row.output, "error": row.error} for row in WorkflowRun.objects.all()],
        ]
        assert "Retained note" not in json.dumps(retained)
        prepared = next(run.output["prepared"] for run in runs if "prepared" in run.output)
        assert not File.objects.filter(sqid=prepared["parts"][0]["file_id"]).exists()


def test_recognition_runs_with_registered_pure_provider(step_evidence):
    actor, file = step_evidence
    page = PageCarrier(
        source_position=0,
        page_position=0,
        image_file_id=str(file.sqid),
        image_digest=file.content_hash,
        width=20,
        height=20,
    )
    run = execute(
        RecognizePageStep,
        {"page": page.model_dump(), "model_id": str(InferenceModel.system_queryset().get().sqid)},
        actor,
    )
    assert run.status == "succeeded" and run.outcome == "recognized"
    output = RecognitionOutput.model_validate(run.output)
    prepared = PreparedDocument(sources=[], pages=[page], parts=[])
    value = ProcessEvidenceInput(
        prepared=prepared,
        recognition=[MapItem[RecognitionOutput](index=0, outcome="recognized", output=output)],
        target_model="storage.File", target_id=str(file.sqid),
    )
    parts, holds = value.carriers()
    assert output.part == parts[0] and holds == []
    assert "Retained note" not in json.dumps(run.output)
    with actor_context(actor):
        envelope = File.system_queryset().get(sqid=output.part.file_id).read_verified(max_bytes=10000)
        assert json.loads(envelope)["value"] == "Retained note"
    with pytest.raises(ValidationError, match="indices"):
        value.model_copy(update={"recognition": [
            MapItem[RecognitionOutput](index=1, outcome="error", error="unavailable"),
        ]}).carriers()
    wrong = output.part.model_copy(update={"source_position": 1})
    with pytest.raises(ValidationError, match="different page"):
        value.model_copy(update={"recognition": [
            MapItem[RecognitionOutput](
                index=0, outcome="recognized", output=RecognitionOutput(page=page, part=wrong),
            ),
        ]}).carriers()
    assert value.model_copy(update={"recognition": [
        MapItem[RecognitionOutput](index=0, outcome="error", error="unavailable"),
    ]}).carriers()[1] == ["recognition_unavailable:0:0"]
    assert DeterministicExtraction.calls == ["recognize"]
    assert StepAttempt.system_queryset().get(step_run__run=run).effect_started_at is not None


def test_mapping_instruction_refusal_does_not_start_an_effect(step_evidence, monkeypatch):
    actor, file = step_evidence
    processed = prepare_and_process(actor, file, profile_config={"unresolved_reasons": ["needs_mapping"]})

    def refuse(self, *, config):
        raise ValueError("Unsupported mapping configuration")

    monkeypatch.setattr(TextProfile, "mapping_instructions", refuse)
    run = execute(InferEvidenceStep, {
        "base_extraction_id": processed.output["extraction_id"],
        "base_revision": 1,
        "target_model": "storage.File",
        "target_id": str(file.sqid),
    }, actor)

    assert run.status == "failed"
    assert StepAttempt.system_queryset().get(step_run__run=run).effect_started_at is None
    assert DeterministicExtraction.calls == ["prepare"]


@pytest.mark.parametrize("fail", [False, True])
def test_inference_retains_a_successor_including_provider_failure(step_evidence, fail):
    actor, file = step_evidence
    processed = prepare_and_process(
        actor, file, profile_config={"unresolved_reasons": ["needs_mapping"]}
    )
    run = execute(
        InferEvidenceStep,
        {
            "base_extraction_id": processed.output["extraction_id"],
            "base_revision": 1,
            "target_model": "storage.File",
            "target_id": str(file.sqid),
        },
        actor,
        config={"fail": fail},
    )
    assert run.status == "succeeded", list(StepAttempt.system_queryset().values_list("error", flat=True))
    assert run.outcome == ("inference_failed" if fail else "inferred")
    assert run.output["revision"] == 2 and Extraction.system_queryset().count() == 2
    assert DeterministicExtraction.calls == ["prepare", "infer"]
    retained = Extraction.system_queryset().get(sqid=run.output["extraction_id"])
    if fail:
        assert retained.outcome["code"] == "provider_failure"
        assert retained.diagnostics[0].code is InferenceDiagnostic.CONTEXT_LIMIT
        assert run.output["inference_failure"]["reason"] == InferenceDiagnostic.CONTEXT_LIMIT.message
        assert "Private provider detail" not in json.dumps(retained.outcome)
    else:
        assert retained.diagnostics == ()
        assert run.output["inference_failure"] is None
    assert run.output["inference_failure"] == InferEvidenceOutput.from_extraction(retained).inference_failure
    stale = execute(
        InferEvidenceStep,
        {
            "base_extraction_id": processed.output["extraction_id"],
            "base_revision": 1,
            "target_model": "storage.File",
            "target_id": str(file.sqid),
        },
        actor,
    )
    assert stale.outcome == "superseded" and stale.output["superseded_by"] == run.output["extraction_id"]
    assert DeterministicExtraction.calls == ["prepare", "infer"]


@pytest.mark.parametrize("idempotent", [False, True])
def test_native_model_retry_keeps_a_safe_diagnostic_and_preserves_effect_policy(step_evidence, monkeypatch, idempotent):
    actor, file = step_evidence
    processed = prepare_and_process(actor, file, profile_config={"unresolved_reasons": ["needs_mapping"]})

    def repeat_limit(*args, **kwargs):
        raise ModelHTTPError(500, "private model", {"error": "token repeat limit: private provider detail"})

    monkeypatch.setattr(InferenceModel, "chat", repeat_limit)
    monkeypatch.setattr("angee.workflows_extraction.steps.map_parts", map_parts)
    monkeypatch.setattr(InferEvidenceStep, "retry", RetryPolicy(max_attempts=2, backoff=timedelta()))
    monkeypatch.setattr(InferEvidenceStep, "effect_idempotent", idempotent)
    run = execute(InferEvidenceStep, {
        "base_extraction_id": processed.output["extraction_id"], "base_revision": 1,
        "target_model": "storage.File", "target_id": str(file.sqid),
    }, actor)
    assert not run.is_terminal and Extraction.system_queryset().count() == 1
    attempt = StepAttempt.system_queryset().get(step_run__run=run)
    assert InferenceDiagnostic.REPETITION_LIMIT.message in attempt.error
    assert "private" not in attempt.error
    if idempotent:
        assert runner.wake() == 1
        run_until(run)
        run.refresh_from_db()
        assert run.status == "failed" and run.outcome == "error"
        assert run.failure_reason == InferenceDiagnostic.REPETITION_LIMIT.message
    else:
        reader = get_user_model().objects.create_user(username="inference-retry-reader")
        run.version.workflow.with_actor(actor).grant_record_access("viewer", reader)
        step = StepRun.objects.with_actor(reader).get(run=run)
        assert step.waiting_kind == "error" and step.requires_duplicate_acknowledgement
        assert step.wait_reason == f"possible duplicate effect: {InferenceDiagnostic.REPETITION_LIMIT.message}"
        assert not attempt.with_actor(reader).has_access("read__error")
        assert attempt.with_actor(actor).has_access("read__error")
    assert Extraction.system_queryset().count() == 1


def test_unclassified_recognition_retry_uses_a_generic_diagnostic(step_evidence, monkeypatch):
    actor, file = step_evidence

    def temporary(*args, **kwargs):
        raise TransientInferenceError("Private integration detail")

    monkeypatch.setattr("angee.workflows_extraction.steps.recognize_page", temporary)
    page = PageCarrier(
        source_position=0, page_position=0, image_file_id=str(file.sqid),
        image_digest=file.content_hash, width=20, height=20,
    )
    run = execute(RecognizePageStep, {
        "page": page.model_dump(), "model_id": str(InferenceModel.system_queryset().get().sqid),
    }, actor)
    attempt = StepAttempt.system_queryset().get(step_run__run=run)
    assert InferenceDiagnostic.TEMPORARY_FAILURE.message in attempt.error
    assert "Private integration detail" not in attempt.error
    step = StepRun.system_queryset().get(run=run)
    assert step.wait_reason == f"possible duplicate effect: {InferenceDiagnostic.TEMPORARY_FAILURE.message}"


def test_unconfigured_inference_routes_to_review_with_reason(step_evidence):
    actor, file = step_evidence
    processed = prepare_and_process(
        actor, file, profile_config={"unresolved_reasons": ["needs_mapping"]}, with_model=False,
    )
    base = Extraction.system_queryset().get(sqid=processed.output["extraction_id"])
    assert not base.inference_configured

    run = execute(InferEvidenceStep, {
        "base_extraction_id": str(base.sqid), "base_revision": 1,
        "target_model": "storage.File", "target_id": str(file.sqid),
    }, actor)
    assert run.status == "succeeded" and run.outcome == "inference_failed"
    assert run.output["inference_failure"]["reason"] == "Select an inference model."
    assert Extraction.system_queryset().count() == 1


def test_unusable_inference_model_routes_to_review_with_reason(step_evidence):
    actor, file = step_evidence
    processed = prepare_and_process(actor, file, profile_config={"unresolved_reasons": ["needs_mapping"]})
    with system_context(reason="fixtures.load"):
        InferenceModel.objects.system_context(reason="fixtures.load").update(status="retired")
    run = execute(InferEvidenceStep, {
        "base_extraction_id": processed.output["extraction_id"], "base_revision": 1,
        "target_model": "storage.File", "target_id": str(file.sqid),
    }, actor)
    assert run.status == "succeeded" and run.outcome == "inference_failed"
    assert run.output["inference_failure"]["reason"] == "Select an available inference model."
    assert Extraction.system_queryset().count() == 1


def test_unusable_retained_recognition_model_routes_to_review(step_evidence):
    actor, file = step_evidence
    processed = prepare_and_process(
        actor, file, profile_config={"unresolved_reasons": ["needs_mapping"]}, recognized=True,
    )
    retained_model = InferenceModel.system_queryset().get()
    with actor_context(actor):
        with system_context(reason="fixtures.load"):
            replacement = InferenceModel.objects.create(
                provider_id=retained_model.provider_id, name="replacement", model_use="multimodal",
            )
    with system_context(reason="fixtures.load"):
        InferenceModel.objects.system_context(reason="fixtures.load").filter(pk=retained_model.pk).update(status="retired")
    run = execute(InferEvidenceStep, {
        "base_extraction_id": processed.output["extraction_id"], "base_revision": 1,
        "target_model": "storage.File", "target_id": str(file.sqid), "model_id": str(replacement.sqid),
    }, actor)
    assert run.status == "succeeded" and run.outcome == "inference_failed"
    assert run.output["inference_failure"]["reason"] == "Select an available inference model."


def test_inference_programming_failure_remains_a_failed_step(step_evidence, monkeypatch):
    actor, file = step_evidence
    processed = prepare_and_process(actor, file, profile_config={"unresolved_reasons": ["needs_mapping"]})

    def broken(*args, **kwargs):
        raise RuntimeError("Bad inference implementation")

    monkeypatch.setattr("angee.workflows_extraction.steps.map_parts", broken)
    run = execute(InferEvidenceStep, {
        "base_extraction_id": processed.output["extraction_id"], "base_revision": 1,
        "target_model": "storage.File", "target_id": str(file.sqid),
    }, actor)
    assert run.status == "failed" and run.outcome == "error"
    assert Extraction.system_queryset().count() == 1


def test_native_text_acquisition_drops_script_and_checks_digest(step_evidence):
    actor, source = step_evidence
    content = b"<p>Retained note</p><script>ignore</script>"
    with actor_context(actor):
        MimeType.objects.get_or_create(mime_type="text/html", defaults={"category": "document", "label": "HTML"})
        row, _created = File.objects.ingest_bytes(content, filename="note.html", drive_id=str(source.drive.sqid))
        prepared = prepare_pages(
            [row], [], profile=TextProfile(), config=ExtractionConfig(), actor=actor, heartbeat=lambda: None,
        )
        retained = File.objects.get(sqid=prepared.parts[0].file_id)
        assert json.loads(retained.read_verified(max_bytes=10000))["value"] == "Retained note"
        assert prepared.recognition_pages == []
        row.content_hash = "0" * 64
        with pytest.raises(ValidationError) as caught:
            prepare_pages(
                [row], [], profile=TextProfile(), config=ExtractionConfig(), actor=actor, heartbeat=lambda: None,
            )
        assert caught.value.code == AcquisitionFailure.SOURCE_READ
        assert caught.value.messages == ["The document bytes could not be verified."]


def test_inference_preserves_the_retained_recognition_model(step_evidence):
    actor, file = step_evidence
    processed = prepare_and_process(
        actor, file, profile_config={"unresolved_reasons": ["needs_mapping"]}, recognized=True,
    )
    recognized = Extraction.system_queryset().get(sqid=processed.output["extraction_id"])
    model = InferenceModel.system_queryset().get()
    run = execute(
        InferEvidenceStep,
        {
            "base_extraction_id": str(recognized.sqid),
            "base_revision": recognized.revision,
            "target_model": "storage.File",
            "target_id": str(file.sqid),
        },
        actor,
    )
    assert run.status == "succeeded" and run.outcome == "inferred"
    successor = Extraction.system_queryset().get(sqid=run.output["extraction_id"])
    assert successor.recognition_model_id == model.pk and successor.model_id == model.pk
    assert set(successor.used_model_roles) == {"mapping", "recognition"}


def test_explicit_correspondence_finalizes_the_held_candidate_without_inference(evidence, step_evidence):
    retain, values = evidence
    actor, _file = step_evidence
    first = retain()
    candidate = deepcopy(values["result"].value)
    candidate["documents"][0]["lines"].reverse()
    held = retain(base=first, request_key="held", result=replace(values["result"], value=candidate))
    assert held.awaiting_correspondence
    document = first.document_refs[0]
    run = execute(
        InferEvidenceStep,
        {
            "base_extraction_id": str(held.sqid),
            "base_revision": held.revision,
            "allow_inference": False,
            "target_model": "storage.File",
            "target_id": str(values["target"].sqid),
            "identity_mapping": {
                "/documents/0": document.identity,
                "/documents/0/lines/0": document.lines[1].identity,
                "/documents/0/lines/1": document.lines[0].identity,
            },
        },
        actor,
    )
    assert run.status == "succeeded" and run.outcome == "inferred"
    finalized = Extraction.system_queryset().get(sqid=run.output["extraction_id"])
    assert finalized.result == held.result and finalized.revision == held.revision + 1
    assert DeterministicExtraction.calls == []
    assert (held.model_id, held.recognition_model_id) == (None, None)
    assert (finalized.model_id, finalized.recognition_model_id) == (None, None)


def test_held_text_pass_is_inferred_before_identity_correspondence(evidence, step_evidence, monkeypatch):
    """A reprocessed text pass that cannot see retained lines owes inference, not a review."""
    from angee.workflows_extraction import steps as step_module

    retain, values = evidence
    actor, _file = step_evidence
    first = retain()
    text_pass = deepcopy(first.result)
    text_pass["documents"][0]["lines"] = []
    held = retain(request_key="text-pass", result=replace(
        values["result"], value=text_pass, claims={}, provider_metadata={"unresolved_reasons": ["needs_mapping"]},
    ))
    assert held.awaiting_correspondence

    def infer(parts, schema, model, *, config, instructions):
        DeterministicExtraction.calls.append("infer")
        return MappingResult(first.result, {}, {})

    def normalize(self, sources, parts, schema, *, value, claims, metadata, config, recognition_used=False):
        return Result(value, tuple(parts), claims, ("mapping",), provider_metadata=metadata)

    monkeypatch.setattr(step_module, "map_parts", infer)
    monkeypatch.setattr(NotesProfile, "normalize_inference_candidate", normalize)
    run = execute(InferEvidenceStep, {
        "base_extraction_id": str(held.sqid),
        "base_revision": held.revision,
        "model_id": str(InferenceModel.system_queryset().get().sqid),
        "target_model": "storage.File",
        "target_id": str(values["target"].sqid),
    }, actor)
    assert run.status == "succeeded", list(StepAttempt.system_queryset().values_list("error", flat=True))
    assert run.outcome == "inferred" and DeterministicExtraction.calls == ["infer"]
    inferred = Extraction.system_queryset().get(sqid=run.output["extraction_id"])
    assert inferred.revision == held.revision + 1 and inferred.document_map == first.document_map


def test_cross_target_original_source_is_rejected_before_inference(step_evidence):
    admin, source = step_evidence
    processed = prepare_and_process(admin, source)
    original = Extraction.system_queryset().get(sqid=processed.output["extraction_id"])
    reader = get_user_model().objects.create_user(username="separate-target-owner")
    with actor_context(reader):
        target, _created = File.objects.ingest_bytes(
            b"Separate target", filename="target.txt", owner_id=reader.pk, drive_id=str(source.drive.sqid)
        )
    with actor_context(admin), pytest.raises(ValidationError, match="belongs to the extraction target"):
        Extraction.objects.retain_result(
            sources=original.document_sources(),
            result=Result(
                original.result,
                original.document_parts(),
                dict(original.claims),
                provider_metadata={"unresolved_reasons": ["needs_mapping"]},
            ),
            target=target,
            actor=admin,
            profile=TextProfile.key,
            schema=SCHEMA,
            request_key="separate_target",
        )
    assert "infer" not in DeterministicExtraction.calls
    assert DeterministicExtraction.calls == ["prepare"]


def test_unsupported_source_retains_an_explicit_source_hold(step_evidence):
    actor, source = step_evidence
    with actor_context(actor):
        file, _created = File.objects.ingest_bytes(
            b"\x00opaque",
            filename="source.bin",
            drive_id=str(source.drive.sqid),
        )
        prepared = prepare_pages(
            [file], [], profile=TextProfile(), config=ExtractionConfig(), actor=actor,
            heartbeat=lambda: None,
        )
    run = execute(
        ProcessEvidenceStep,
        {
            "prepared": prepared.model_dump(mode="json"),
            "recognition": [],
            "target_model": "storage.File",
            "target_id": str(file.sqid),
        },
        actor,
    )
    assert run.status == "succeeded" and run.outcome == "source_hold"
    row = Extraction.system_queryset().get(sqid=run.output["extraction_id"])
    assert row.outcome["kind"] == "failed" and row.unresolved_reasons == ("unsupported_media_type:0",)
    inferred = execute(
        InferEvidenceStep,
        {
            "base_extraction_id": str(row.sqid),
            "base_revision": row.revision,
            "target_model": "storage.File",
            "target_id": str(file.sqid),
        },
        actor,
    )
    assert inferred.outcome == "source_unavailable" and DeterministicExtraction.calls == []


def test_partial_recognition_failure_blocks_inference_before_provider_call(step_evidence):
    actor, file = step_evidence
    with actor_context(actor):
        prepared = DeterministicExtraction().prepare(
            [file], [], profile=TextProfile(), config=ExtractionConfig(), actor=actor,
            heartbeat=lambda: None,
        )
    prepared.pages.append(
        PageCarrier(
            source_position=0,
            page_position=1,
            image_file_id=str(file.sqid),
            image_digest=file.content_hash,
            width=20,
            height=20,
        )
    )
    processed = execute(
        ProcessEvidenceStep,
        {
            "prepared": prepared.model_dump(mode="json"),
            "recognition": [{"index": 0, "outcome": "error", "error": "unavailable"}],
            "target_model": "storage.File",
            "target_id": str(file.sqid),
        },
        actor,
    )
    assert processed.status == "succeeded" and processed.outcome == "source_hold"
    base = Extraction.system_queryset().get(sqid=processed.output["extraction_id"])
    with actor_context(actor):
        assert base.document_parts() and base.outcome["code"] == "source_hold"
    inferred = execute(
        InferEvidenceStep,
        {
            "base_extraction_id": str(base.sqid),
            "base_revision": base.revision,
            "target_model": "storage.File",
            "target_id": str(file.sqid),
        },
        actor,
    )
    assert inferred.status == "succeeded" and inferred.outcome == "source_unavailable"
    assert DeterministicExtraction.calls == ["prepare"]


@pytest.mark.parametrize("media_type", ["image/png", "application/pdf"])
def test_native_acquisition_retains_bounded_rasters(step_evidence, media_type):
    actor, source = step_evidence
    content = io.BytesIO()
    if media_type == "image/png":
        with Image.new("RGB", (120, 80), "white") as image:
            image.save(content, format="PNG")
        filename = "page.png"
    else:
        with pdfium.PdfDocument.new() as document:
            document.new_page(120, 80).close()
            document.save(content)
        filename = "page.pdf"
    with actor_context(actor):
        MimeType.objects.get_or_create(mime_type=media_type, defaults={"category": "document", "label": media_type})
        file, _created = File.objects.ingest_bytes(
            content.getvalue(),
            filename=filename,
            drive_id=str(source.drive.sqid),
        )
        prepared = prepare_pages(
            [file],
            [],
            profile=TextProfile(),
            config=ExtractionConfig(max_edge=60),
            actor=actor,
            heartbeat=lambda: None,
        )
        page = prepared.recognition_pages[0]
        retained = File.objects.get(sqid=page.image_file_id)
        assert max(page.width, page.height) == 60
        assert retained.content_hash == page.image_digest and retained.upload_state == "ready"
        assert page.image(retained).image_bytes


def test_document_extraction_start_form_offers_a_model_picker_per_role():
    """The run input chooses the models, so its start form carries the pickers, one schema per path."""
    path = Path(__file__).parents[1] / "resources/install/100_workflows.workflow.yaml"
    definition, issues = Definition.check(yaml.safe_load(path.read_text())["rows"][0]["fields"]["draft"])
    assert not issues and definition is not None
    pickers = {
        path: relation["filters"][0]["value"]
        for path, relation, _ in relation_positions(definition.input_schema, {"model": "x", "recognition_model": "y"})
    }
    assert pickers == {("model",): ["chat", "multimodal"], ("recognition_model",): ["image", "multimodal"]}


@pytest.mark.parametrize("with_inference", [False, True])
def test_document_extraction_installs(execution, with_inference):
    """The shipped graph can feed its exact retained revision into native inference."""
    actor, _sent = execution
    path = Path(__file__).parents[1] / "resources/install/100_workflows.workflow.yaml"
    fields = yaml.safe_load(path.read_text())["rows"][0]["fields"]
    if with_inference:
        fields["draft"]["nodes"]["process_evidence"]["next"] = {
            "processed": "infer_evidence", "source_hold": "infer_evidence",
        }
        fields["draft"]["nodes"]["infer_evidence"] = {
            "step": "infer_evidence",
            "input": {
                "base_extraction_id": {"from": "process_evidence", "path": ["extraction_id"]},
                "base_revision": {"from": "process_evidence", "path": ["revision"]},
                "target_model": {"from": "input", "path": ["target_model"]},
                "target_id": {"from": "input", "path": ["target_id"]},
            },
        }
        fields["draft"]["results"] = [{"from": "infer_evidence"}]
    _definition, issues = Definition.check(fields["draft"])
    assert not issues
    workflow = load_workflow(fields["draft"], key=fields["key"], actor=actor)
    assert workflow.published_id is not None
