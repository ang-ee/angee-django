"""Standalone Django test app, independent of the composed host."""

SECRET_KEY = "base-contract-tests"
INSTALLED_APPS = ["django.contrib.contenttypes", "django.contrib.auth", "rebac", "angee.base", "tests.base_contracts"]
DATABASES = {alias: {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"} for alias in ("default", "routed")}
AUTHENTICATION_BACKENDS = ["rebac.backends.auth.RebacBackend", "django.contrib.auth.backends.ModelBackend"]
