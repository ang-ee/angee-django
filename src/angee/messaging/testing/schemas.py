"""Native console schemas used by the messaging graph tests."""

from typing import Any

from angee.graphql.testing.schemas import addon_schema


def nexus_console_schema() -> Any:
    from angee.messaging import schema as messaging_schema
    from angee.nexus import schema as nexus_schema
    from angee.parties import schema as parties_schema

    return addon_schema(parties_schema.schemas, "console", messaging_schema.schemas, nexus_schema.schemas)
