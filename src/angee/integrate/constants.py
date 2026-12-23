"""Dependency-free live bridge task constants.

Autoconfig imports this module while composing Django settings, before the app
registry is ready and before any worker-only vendor SDK should load. Keep it to
plain values: no Django models, no qrcode/Pillow, and no vendor bindings.
"""

from __future__ import annotations

SYNC_BRIDGE_TASK = "integrate.sync_bridge_now"

RUN_SESSION_TASK = "integrate.run_bridge_session"
"""Celery task that runs one bridge's live session for its connection lifetime."""

ENSURE_SESSIONS_TASK = "integrate.ensure_bridge_sessions"
"""Celery beat task that restarts live-capable connected bridges."""

RECONCILER_INTERVAL = 60.0
"""Beat period for :data:`ENSURE_SESSIONS_TASK`."""

DISCOVERY_TASK = "integrate.discover_connection"
"""Discover the resource authorized by an attached credential."""

DISCOVERY_TASK_EXPIRES = RECONCILER_INTERVAL
"""Pending rows recover an expired or lost dispatch on the next scheduler tick."""

SESSION_START_EXPIRES = RECONCILER_INTERVAL
"""Discard an unconsumed live-session start after one reconciler tick."""

WAKE_SECONDS = 20.0
"""Upper bound between live-session desired-state / shutdown / lock checks."""

STOP_JOIN_SECONDS = 30.0
"""How long a stopping live session waits for the vendor connection to unwind."""

SESSION_PROCESS_STOP_SECONDS = WAKE_SECONDS + STOP_JOIN_SECONDS + 5.0
"""Process shutdown allows one session wake, vendor cleanup, and headroom."""

DISCOVERY_ATTEMPT_LIMIT = 5
"""Maximum remote discovery attempts for one connection generation."""
