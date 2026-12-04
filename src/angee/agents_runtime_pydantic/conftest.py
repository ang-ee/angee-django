"""Load the attribution baseline after the host's database plugin."""

from angee.jobs.testing import capture_tasks as capture_tasks

pytest_plugins = ("angee.provenance.testing.fixtures",)
