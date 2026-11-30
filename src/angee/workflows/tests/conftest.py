"""Load the support plugins for this addon test host."""

pytest_plugins = [
    "angee.base.testing.packages",
    "angee.provenance.testing.fixtures",
    "angee.workflows.testing.fixtures",
    "angee.workflows.testing.steps",
    "angee.workflows.testing.review",
    "angee.workflows.testing.triggers",
]
