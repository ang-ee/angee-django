"""Operator addon — browser bridge to the local Angee operator daemon.

It contributes the console GraphQL field
(``operator_connection``, which mints a scoped browser token) and the REBAC schema
that gates it, plus the ``OperatorDaemon`` server-side bridge Django uses to drive
the daemon over its REST API. The daemon still owns all
stack/service/source/workspace lifecycle; this addon only reaches it.
"""
