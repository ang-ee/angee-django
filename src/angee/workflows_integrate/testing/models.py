"""Generic workflow bridge shared by admission and stream recovery proofs."""

from typing import Any

from angee.base.fields.implementation import ImplClassField
from angee.integrate.impl import BridgeImpl
from angee.integrate.models import Bridge
from angee.workflows_integrate.sync import SyncCycleBridge


class SyncCycleTestBridge(SyncCycleBridge, Bridge, inherits="integrate.Integration"):
    """Snapshot plain configured input with no additional scope to lock."""

    sync_workflow_key = "test_sync_cycle"

    class Meta(Bridge.Meta):
        abstract = True
        rebac_resource_type = "workflows_integrate_testing/sync_cycle_test_bridge"

    def sync_workflow_input(self) -> Any:
        return self.config.get("input", {})

    def lock_sync_scope(self) -> None:
        """This fixture has no upstream scope records."""


class Adapter(BridgeImpl):
    """Declare a capability that learns its account during discovery."""

    key = "workflow_test_connection"
    registry_setting = "ANGEE_TEST_WORKFLOW_CONNECTION_CLASSES"
    label = "Workflow test connection"
    requires_connection_discovery = True


class ConnectionBridge(Bridge, inherits="integrate.Integration"):
    """Exercise workflow waits for bridge discovery."""

    connection_impl = ImplClassField(Adapter, default=Adapter.key)

    class Meta(Bridge.Meta):
        abstract = True
        rebac_resource_type = "workflows_integrate_testing/connection_bridge"
