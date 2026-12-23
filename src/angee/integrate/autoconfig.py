"""Settings fragments required by Angee integration."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TypedDict

from angee.integrate.constants import ENSURE_SESSIONS_TASK, RECONCILER_INTERVAL, RUN_SESSION_TASK, SYNC_BRIDGE_TASK

_Settings = TypedDict(
    "_Settings",
    {
        "ANGEE_JOB_INFLIGHT:append": dict[str, str],
        "ANGEE_JOB_KINDS:append": dict[str, str],
        "ANGEE_JOB_EXPLICIT_QUEUES:append": dict[str, str],
        "CELERY_BEAT_SCHEDULE:append": dict[str, dict[str, object]],
        "ANGEE_INTEGRATE_OAUTH_CLIENTS": Sequence[Mapping[str, object]] | Mapping[str, Mapping[str, object]],
        "ANGEE_INTEGRATE_OAUTH_STATE_TTL": int,
        "ANGEE_INTEGRATE_ALLOW_LOCAL_OAUTH_STATE_CACHE": bool,
        "ANGEE_OIDC_DISCOVERY_TTL": int,
        "ANGEE_OIDC_JWKS_TTL": int,
        "ANGEE_FIELD_MAPPING_CLASSES": dict[str, str],
        "ANGEE_HTTP_API_CONNECTION_CLASSES": dict[str, str],
        "ANGEE_OAUTH_PROVIDER_TYPE_CLASSES": dict[str, str],
        "ANGEE_RESOURCE_SOURCE_CLASSES.url": str,
        "ANGEE_GRAPHQL_RELATED_COUNTS:append": list[str],
    },
)

SETTINGS: _Settings = {
    "ANGEE_JOB_INFLIGHT:append": {"integrate": "angee.integrate.jobs.inflight"},
    "ANGEE_JOB_KINDS:append": {SYNC_BRIDGE_TASK: "bulk", RUN_SESSION_TASK: "live"},
    "ANGEE_JOB_EXPLICIT_QUEUES:append": {"live": "angee.integrate.registry.live_session_queues"},
    "CELERY_BEAT_SCHEDULE:append": {
        "integrate.sync_due_bridges": {
            "task": "integrate.sync_due_bridges",
            "schedule": 60.0,
        },
        ENSURE_SESSIONS_TASK: {
            "task": ENSURE_SESSIONS_TASK,
            "schedule": RECONCILER_INTERVAL,
        },
    },
    # OAuth connection substrate. Host-provided OAuth client registrations (secrets
    # included) are declared here and synced by ``manage.py oauth_clients``; the
    # public catalogue is seeded from install-tier resources instead. The TTL bounds
    # the single-use redirect state record (shared by connect and OIDC login).
    "ANGEE_INTEGRATE_OAUTH_CLIENTS": (),
    "ANGEE_INTEGRATE_OAUTH_STATE_TTL": 600,
    "ANGEE_INTEGRATE_ALLOW_LOCAL_OAUTH_STATE_CACHE": False,
    # Lifetime of a cached metadata discovery document; OAuth and OIDC registrations
    # both discover through integrate (the key keeps its historical OIDC name).
    "ANGEE_OIDC_DISCOVERY_TTL": 3600,
    # Lifetime of PyJWT's cached JWK set for ID-token verification (connect and login).
    "ANGEE_OIDC_JWKS_TTL": 3600,
    "ANGEE_FIELD_MAPPING_CLASSES": {},
    "ANGEE_HTTP_API_CONNECTION_CLASSES": {"http_api": "angee.integrate.impl.HttpApiImpl"},
    "ANGEE_OAUTH_PROVIDER_TYPE_CLASSES": {
        "generic_oauth2": "angee.integrate.oauth.providers.GenericOAuth2",
    },
    # Networked resource manifests belong to integrate's outbound HTTP owner; the
    # resources addon reads the settings registry lazily when entries materialize.
    "ANGEE_RESOURCE_SOURCE_CLASSES.url": "angee.integrate.resource_source.UrlSource",
    "ANGEE_GRAPHQL_RELATED_COUNTS:append": ["angee.integrate.schema.related_counts"],
}
"""Django settings contributed when the integrate addon is installed."""
