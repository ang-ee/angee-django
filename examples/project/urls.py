"""URL routes for the example project."""

from django.conf import settings
from django.http import FileResponse, HttpRequest
from django.urls import include, path
from django.views.decorators.csrf import ensure_csrf_cookie


@ensure_csrf_cookie
def index(request: HttpRequest) -> FileResponse:
    """Serve the one-page notes client and hand the browser its CSRF cookie."""

    return FileResponse((settings.BASE_DIR / "web" / "index.html").open("rb"))


urlpatterns = [
    path("", index),
    path("graphql/", include("angee.graphql.urls")),
]
