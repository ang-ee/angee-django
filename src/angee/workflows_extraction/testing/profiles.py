"""Deterministic typed profile for the extraction workflow tests."""

from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from angee.extraction.contracts import DocumentPart, Result, Source
from angee.extraction.enums import ExtractionRole
from angee.extraction.inference import derive_text_claims
from angee.extraction.profiles import ExtractionProfile


class TextProfileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    unresolved_reasons: list[str] = Field(default_factory=list, max_length=10)


class TextProfile(ExtractionProfile):
    key = "step_text"
    config_model = TextProfileConfig

    def process_parts(
        self,
        sources: Sequence[Source],
        parts: Sequence[DocumentPart],
        schema: dict[str, Any],
        *,
        config: dict[str, Any],
        recognition_used: bool = False,
    ) -> Result:
        value = {"text": "\n".join(str(part.value) for part in parts)}
        return Result(
            value,
            tuple(parts),
            derive_text_claims(value, parts),
            (ExtractionRole.RECOGNITION,) if recognition_used else (),
            provider_metadata={"unresolved_reasons": config.get("unresolved_reasons", [])},
        )

    def normalize_inference_candidate(
        self,
        sources: Sequence[Source],
        parts: Sequence[DocumentPart],
        schema: dict[str, Any],
        *,
        value: dict[str, Any],
        claims: dict[str, list[dict[str, Any]]],
        metadata: dict[str, Any],
        config: dict[str, Any],
        recognition_used: bool = False,
    ) -> Result:
        return Result(value, tuple(parts), claims, (ExtractionRole.MAPPING,), provider_metadata=metadata)
