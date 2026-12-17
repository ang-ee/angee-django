"""Settings IAM adds to every host."""

SETTINGS = {
    "AUTH_USER_MODEL": "iam.User",
    # Django's standard rules, for passwords a person types. Django's own default is none.
    "AUTH_PASSWORD_VALIDATORS": [
        {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
        {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
        {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
        {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
    ],
    "MIDDLEWARE:append": [
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.middleware.csrf.CsrfViewMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "rebac.middleware.ActorMiddleware",
        "axes.middleware.AxesMiddleware",
    ],
    # Axes first, so a locked-out sign-in never reaches the password check.
    "AUTHENTICATION_BACKENDS:append": [
        "axes.backends.AxesStandaloneBackend",
        "angee.iam.backends.ModelBackend",
    ],
    # Five wrong tries lock that username from that IP for an hour. Axes' default locks the
    # whole IP, so one person's typos would lock out everyone in the same office.
    "AXES_FAILURE_LIMIT": 5,
    "AXES_COOLOFF_TIME": 1,
    "AXES_LOCKOUT_PARAMETERS": [["username", "ip_address"]],
    # IAM owns the platform-admin role.
    "REBAC_UNIVERSAL_ADMIN_ROLE": "angee/role:admin",
    # Nothing calls Django's has_perm; IAM asks rebac directly.
    "SILENCED_SYSTEM_CHECKS:append": ["rebac.W001"],
}
