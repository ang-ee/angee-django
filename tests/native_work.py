"""Compatibility for shared probes launched with Django's native unittest runner."""

from django.core.management import call_command

from angee.work.testing.fixtures import WorkCase as NativeWorkCase


class WorkCase(NativeWorkCase):
    """Load permissions after a native unittest flush."""

    def setUp(self):
        call_command("rebac", "sync", verbosity=0)
        super().setUp()
