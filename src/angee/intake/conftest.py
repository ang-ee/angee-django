"""Load resource declarations and attribution after native host database setup."""

from angee.base.testing.packages import addon_fixture_resources as addon_fixture_resources

pytest_plugins = ("angee.provenance.testing.fixtures",)
