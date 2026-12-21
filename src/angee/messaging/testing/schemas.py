"""Native console schemas used by the messaging graph tests."""

from typing import Any

from angee.graphql.testing.schemas import addon_schema


def console_schema() -> Any:
    """The parties and messaging console schema, composed as a host composes it."""

    from angee.messaging import schema as messaging_schema
    from angee.parties import schema as parties_schema

    return addon_schema(parties_schema.schemas, "console", messaging_schema.schemas)
