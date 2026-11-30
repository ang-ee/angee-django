"""Load the native attribution host's fixture providers."""

from angee.projects.testing.fixtures import activity_catalog as activity_catalog

pytest_plugins = ["angee.provenance.testing.fixtures"]
