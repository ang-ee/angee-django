"""Legacy bridge adapter used by the remaining shared integration callers."""

from angee.base.fields.implementation import ImplClassField
from angee.integrate.models import Bridge
from angee.integrate.testing.adapters import ConnectionAdapter as ConnectionAdapter
from angee.integrate.testing.adapters import LiveConnectionAdapter as LiveConnectionAdapter
from angee.integrate.testing.integration import Integration
from angee.integrate.tests.autoconfig import CONNECTION_CLASSES as CONNECTION_CLASSES


class ConnectionBridge(Bridge, Integration):
    """Use real Integration and Bridge admission and settlement."""

    connection_impl = ImplClassField(ConnectionAdapter, default="connection")
    live_impl_field = "connection_impl"

    @property
    def backend(self) -> ConnectionAdapter:
        return self.capability_impl

    class Meta(Bridge.Meta):
        abstract = False
        app_label = "integrate"
        db_table = "test_integrate_connection_bridge"
        rebac_resource_type = "integrate/integration"
