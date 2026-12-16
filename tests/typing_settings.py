"""Isolated framework typing through native Django and composition settings.

Projects select their own authored isolated settings module through django-stubs.
This fixture always composes framework roots into its disposable mypy cache.
"""

from __future__ import annotations

import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

from angee.base.conf import configure
from tests.composed_host import COMPOSED_TEST_TIMEOUT as composed_test_timeout
from tests.composed_host import framework_apps

if os.environ.get("ANGEE_PROJECT_DIR"):
    raise ImproperlyConfigured(
        "tests.typing_settings is the isolated framework fixture; unset ANGEE_PROJECT_DIR. "
        "Projects select an authored isolated Django settings module through django-stubs."
    )

# Parallel checkers share this output and serialize through the native writer lease.
os.environ.setdefault("DJANGO_COMPOSE_WAIT", str(composed_test_timeout))

ASGI_APPLICATION: str
ANGEE_PROJECT_YAML_SETTINGS: frozenset[str]
ANGEE_WEB_STATEMENT_TIMEOUT: int
ANGEE_DB_PREPARED_STATEMENTS_MAX: int
ANGEE_PROFILING_ALLOW_PRODUCTION: bool
ANGEE_JOBS_DRAIN_DELAY: float
ANGEE_JOBS_STOP_GRACE: str | float | None
ANGEE_JOB_QUEUES: str | None
CELERY_TASK_SOFT_TIME_LIMIT: int
CELERY_TASK_TIME_LIMIT: int

BASE_DIR = Path(__file__).resolve().parents[1]
SECRET_KEY = "framework-type-checking"
COMPOSE_OUTPUT_DIR = BASE_DIR / ".mypy_cache" / "typing_runtime"
COMPOSE_OUTPUT_MODULE = "typing_runtime"
INSTALLED_APPS = framework_apps()
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
ANGEE_MONEY_REFERENCE_CURRENCY = "USD"
configure(globals())
