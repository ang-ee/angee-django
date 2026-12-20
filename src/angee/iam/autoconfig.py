"""Settings IAM adds to every host."""

SETTINGS = {
    "ANGEE_IMPL_CHOICES_ADMISSION": "angee.iam.permissions.is_platform_admin",
    "AUTH_USER_MODEL": "iam.User",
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
        "angee.iam.middleware.ViewAsMiddleware",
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
    "REBAC_UNIVERSAL_ADMIN_ROLE": "angee/role:admin",
    # Angee asks rebac directly, never Django's has_perm, so rebac's auth backend is not installed.
    "SILENCED_SYSTEM_CHECKS:append": ["rebac.W001"],
}
