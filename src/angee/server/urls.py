"""Root URLconf: readiness, then each enabled addon's ``urls`` module under its app label."""

from __future__ import annotations

from django.urls import include, path

from angee.base.addons import addon_modules
from angee.server.views import readiness

READINESS_ROUTE = "health/ready"

urlpatterns = [
    path(READINESS_ROUTE, readiness, name="angee-server-readiness"),
    *(
        path(f"{config.label}/", include(module))
        for config, module in addon_modules("urls")
        if config.name != __package__
    ),
]
