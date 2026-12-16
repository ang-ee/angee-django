"""Settings IAM adds to every host."""

SETTINGS = {
    "AUTH_USER_MODEL": "iam.User",
    # IAM owns the platform-admin role.
    "REBAC_UNIVERSAL_ADMIN_ROLE": "angee/role:admin",
    # Nothing calls Django's has_perm; IAM asks rebac directly.
    "SILENCED_SYSTEM_CHECKS:append": ["rebac.W001"],
}
