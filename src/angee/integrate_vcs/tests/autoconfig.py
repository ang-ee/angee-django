"""Register the test backend before model fields are materialized."""

SETTINGS = {"ANGEE_VCS_BACKEND_CLASSES.stub": "angee.integrate_vcs.testing.StubVCSBackend"}
