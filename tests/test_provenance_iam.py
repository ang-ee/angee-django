"""Optional IAM donor preserves source state through native app population."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("order", ["iam-first", "provenance-first", "no-iam", "iam-only"])
def test_iam_principal_donor_is_optional_and_order_independent(order: str) -> None:
    script = '''
import os
import sys
os.environ.pop("DJANGO_SETTINGS_MODULE", None)
from django.apps import AppConfig
from django.conf import settings
class BareGraphQL(AppConfig):
    name = "angee.graphql"
    label = "graphql"
selected = {
    "iam-first": ["angee.iam", "angee.provenance"],
    "provenance-first": ["angee.provenance", "angee.iam"],
    "no-iam": ["angee.provenance"],
    "iam-only": ["angee.iam"],
}[sys.argv[1]]
settings.configure(
    INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth", "rebac", "simple_history",
                    "angee.base", "__main__.BareGraphQL", *selected],
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
    SECRET_KEY="optional-iam-donor", ANGEE_CHANGESET_MODEL="provenance.Changeset",
)
import django
django.setup()
from django.apps import apps
from django.db.migrations.state import ModelState
if sys.argv[1] == "iam-only":
    from angee.iam.models import User
    assert not any(base.__name__ == "StatementSourceMixin" for base in User.__mro__)
    assert not any(name == "angee.provenance" or name.startswith("angee.provenance.") for name in sys.modules)
    raise SystemExit(0)
from angee.provenance import models as provenance
if sys.argv[1] == "no-iam":
    assert not hasattr(provenance, "UserSource")
    assert "angee.iam.models" not in sys.modules
else:
    from django_compose.model_composition import ModelComposition
    from angee.iam.models import User
    donor = provenance.UserSource
    composition = ModelComposition.discover((apps.get_app_config("iam"), apps.get_app_config("provenance")))
    assert composition.donors(User) == (donor,)
    from django.test.utils import isolate_apps
    def concrete(*bases):
        # One name in separate registries: a self-reference (merged_into) names the same target.
        with isolate_apps():
            meta = type("Meta", (User.Meta,), {"abstract": False, "app_label": "iam"})
            model = type("User", bases, {"__module__": __name__, "Meta": meta})
            return model, {name: field.deconstruct()[1:]
                           for name, field in ModelState.from_model(model).fields.items()}
    ComposedUser, composed = concrete(donor, User)
    assert composed == concrete(User)[1]
    for kind in ("person", "service"):
        for active in (False, True):
            user = ComposedUser(kind=kind, is_active=active)
            assert user.source_kind == ("person" if kind == "person" and active else None)
'''
    root = Path(__file__).resolve().parents[1]
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join((str(root), str(root / "src")))}
    result = subprocess.run(
        [sys.executable, "-c", script, order], cwd=root, env=environment,
        text=True, capture_output=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
