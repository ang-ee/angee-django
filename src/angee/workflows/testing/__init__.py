"""Workflow test fixtures and synchronous drivers over production execution.

Read emitted workflow models from the Django registry. Include
``angee.workflows.testing`` as a companion app when a host needs the synthetic
run subject or the record-change test declarations. The shared framework test
project keeps its legacy table declarations behind its explicit app config.

Pytest suites load ``angee.workflows.testing.fixtures`` for the execution actor,
committed identifier capture and step registration. ``angee.workflows.testing.drivers`` uses
the native registry and workflow verbs to load, start, drive or answer a run.
The same drivers work in a Django ``TransactionTestCase``. Resources loaded by
xref use the normal demo-tier guard unless ``allow_non_dev=True`` is explicit.
"""
