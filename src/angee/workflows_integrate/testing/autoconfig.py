"""Bind the test discovery adapter only in the workflow integration host."""

SETTINGS = {
    "ANGEE_TEST_WORKFLOW_CONNECTION_CLASSES.workflow_test_connection": (
        "angee.workflows_integrate.testing.models.Adapter"
    ),
}
