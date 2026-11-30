"""Load the native timeline host's fixture providers."""

from angee.projects.testing.fixtures import activity_catalog as activity_catalog

pytest_plugins = [
    "angee.provenance.testing.fixtures",
    "angee.workflows.testing.fixtures",
    "angee.workflows.testing.review",
    "angee.workflows.testing.steps",
]
