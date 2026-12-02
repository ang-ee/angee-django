"""Inference roles for tests, shaped as a consumer's role enum is (``InferenceRole``)."""

from enum import StrEnum

from angee.agents.models import IMAGE_INFERENCE_MODEL_USES, TEXT_INFERENCE_MODEL_USES, InferenceModelUse


class Role(StrEnum):
    """Approval roles carrying the catalogue uses that may serve them."""

    MAPPING = "mapping"
    RECOGNITION = "recognition"
    CLASSIFICATION = "classification"
    SUMMARY = "summary"

    @property
    def accepted_model_uses(self) -> frozenset[InferenceModelUse]:
        """Text, image, decision and chat-only roles."""
        return {
            Role.MAPPING: TEXT_INFERENCE_MODEL_USES,
            Role.RECOGNITION: IMAGE_INFERENCE_MODEL_USES,
            Role.CLASSIFICATION: frozenset({InferenceModelUse.DECISION}),
            Role.SUMMARY: frozenset({InferenceModelUse.CHAT}),
        }[self]
