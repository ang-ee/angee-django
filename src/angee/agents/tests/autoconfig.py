"""Register the test backend before model fields are materialized."""

SETTINGS = {"ANGEE_INFERENCE_BACKEND_CLASSES.stub_inference": "angee.agents.testing.providers.StubInferenceBackend"}
