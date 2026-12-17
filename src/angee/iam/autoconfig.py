"""Settings identity contributes: the user model and the request's actor."""

from __future__ import annotations

SETTINGS = {
    "AUTH_USER_MODEL": "iam.User",
    "MIDDLEWARE:append": [
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.middleware.csrf.CsrfViewMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        # Makes the signed-in user the actor of every query in the request.
        "rebac.middleware.ActorMiddleware",
    ],
    # Permission checks go through REBAC directly, not Django's ``has_perm`` bridge.
    "SILENCED_SYSTEM_CHECKS:append": ["rebac.W001"],
}
