"""Settings for the example project: one root app, everything else is composed."""

import os
from pathlib import Path

from angee.base.conf import configure

BASE_DIR = Path(__file__).resolve().parent
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "local-example-only")
DEBUG = True
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "testserver"]
DATABASES = {
    "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": BASE_DIR / "db.sqlite3"},
}

# The project names its root apps. Their dependencies (base, iam, graphql)
# come from each package's own metadata.
INSTALLED_APPS = ["example.notes"]
ANGEE_WEB_ADDONS = ["example.notes"]
COMPOSE_OUTPUT_DIR = BASE_DIR / "runtime"
COMPOSE_OUTPUT_MODULE = "runtime"

configure(globals())
