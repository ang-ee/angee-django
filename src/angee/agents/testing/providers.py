"""Agent inference test providers installed through the implementation registry."""

from typing import Any

from django.apps import apps

from angee.agents.backends import InferenceBackend, InferenceModelSpec
from angee.integrate.credentials import CredentialKind
from angee.integrate.testing.records import make_integration


class StubInferenceBackend(InferenceBackend):
    """In-memory inference backend for tests; canned models ride on ``provider.config``.

    Registered as the ``stub_inference`` key in the test ``ANGEE_INFERENCE_BACKEND_CLASSES`` so
    an ``InferenceProvider(backend_class="stub_inference")`` resolves to it. Each test injects
    ``stub_models`` (a list of ``InferenceModelSpec`` kwargs) through the provider config.
    """

    key = "stub_inference"

    def list_models(self) -> list[InferenceModelSpec]:
        """Return the models configured on the provider's ``config``."""

        return [InferenceModelSpec(**spec) for spec in self.provider.config.get("stub_models", [])]


def make_provider(
    slug: str,
    *,
    backend_class: str = "manual",
    name: str = "Provider",
    kind: Any = CredentialKind.STATIC_TOKEN,
    material: dict[str, Any] | None = None,
    **attrs: Any,
) -> Any:
    """Create an inference provider child row with inherited integration fields."""

    return make_integration(
        slug,
        kind=kind,
        material=material,
        model=apps.get_model("agents", "InferenceProvider"),
        backend_class=backend_class,
        name=name,
        **attrs,
    )
