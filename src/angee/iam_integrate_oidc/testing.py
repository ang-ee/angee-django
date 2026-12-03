"""Schema fixtures for the IAM, integration and OIDC account surface."""

from typing import Any

from angee.graphql.testing.schemas import addon_schema


def account_schema(name: str) -> Any:
    """Build the named bucket shared by IAM and its connection and OIDC extensions."""

    from angee.iam import schema as iam_schema
    from angee.iam_integrate_oidc import schema as oidc_schema
    from angee.integrate import schema as integrate_schema

    return addon_schema(iam_schema.schemas, name, integrate_schema.schemas, oidc_schema.schemas)
