"""The signed-in requester stays the ambient actor with REBAC enforcement off."""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.http import HttpRequest, HttpResponse
from django.test import Client, override_settings
from django.urls import path
from rebac.actors import current_actor, to_subject_ref


def actor_view(request: HttpRequest) -> HttpResponse:
    """Answer the ambient actor the view runs as."""

    del request
    return HttpResponse(str(current_actor()))


urlpatterns = [path("actor/", actor_view)]

MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "rebac.middleware.ActorMiddleware",
    "angee.iam.middleware.RequesterIdentityMiddleware",
]


@pytest.mark.django_db
@pytest.mark.parametrize("enforced", [False, True])
def test_a_request_runs_as_its_signed_in_user_whether_or_not_rebac_enforces(enforced: bool) -> None:
    """Enforcement decides what is checked, never who is asking."""

    user = get_user_model().objects.create_user(username="requester", password="x")
    client = Client()
    client.force_login(user)

    with override_settings(ROOT_URLCONF=__name__, MIDDLEWARE=MIDDLEWARE, REBAC_ENABLED=enforced):
        signed_in = client.get("/actor/").content.decode()
        anonymous = Client().get("/actor/").content.decode()

    assert signed_in == str(to_subject_ref(user))
    assert anonymous != signed_in
    assert anonymous != "None"
    assert current_actor() is None
