"""Fixture-only providers composed beside their production registry owners."""

SETTINGS = {
    "ANGEE_TEST_CONNECTION_CLASSES": {
        "connection": "tests.integrate_fixtures.ConnectionAdapter",
        "live": "tests.integrate_fixtures.LiveConnectionAdapter",
    },
    "ANGEE_VCS_BACKEND_CLASSES.stub": "angee.integrate_vcs.testing.StubVCSBackend",
    "ANGEE_INFERENCE_BACKEND_CLASSES.stub_inference": "angee.agents.testing.providers.StubInferenceBackend",
    "ANGEE_CHANNEL_BACKEND_CLASSES.fake_live": "tests.pairing_backend.FakePairingBackend",
    "ANGEE_WEBFORM_TARGET_CLASSES.tag": "tests.test_webforms_responses.TagTarget",
    "ANGEE_WEBFORM_TARGET_CLASSES.refusing": "tests.test_webforms_responses.RefusingTarget",
    "ANGEE_WEBFORM_TARGET_CLASSES.failing": "tests.test_webforms_responses.FailingTarget",
}
