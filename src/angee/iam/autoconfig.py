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
    # IAM owns the platform-admin role.
    "REBAC_UNIVERSAL_ADMIN_ROLE": "angee/role:admin",
    # Nothing calls Django's has_perm; IAM asks rebac directly.
    "SILENCED_SYSTEM_CHECKS:append": ["rebac.W001"],
}
