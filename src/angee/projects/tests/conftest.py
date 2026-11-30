"""Select the fixture plugins used by the addon test host."""

from angee.projects.testing.fixtures import activity_catalog as activity_catalog

pytest_plugins = ["angee.base.testing.packages", "angee.provenance.testing.fixtures"]
