"""Native bridge probe for integration transport and connection tests."""

from angee.base.fields.implementation import ImplClassField
from angee.integrate.models import Bridge
from angee.integrate.testing.adapters import ConnectionAdapter


class ConnectionBridge(Bridge, inherits="integrate.Integration"):
    """Use real Integration and Bridge admission and settlement."""

    connection_impl = ImplClassField(ConnectionAdapter, default="connection")
    live_impl_field = "connection_impl"

    @property
    def backend(self) -> ConnectionAdapter:
        return self.capability_impl

    class Meta(Bridge.Meta):
        abstract = True
        rebac_resource_type = "integrate_suite/connection_bridge"
