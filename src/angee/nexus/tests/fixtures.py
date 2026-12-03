"""Console schema shared by the Nexus contract tests."""

from angee.graphql.schema import GraphQLSchemas


def console_schema():
    return GraphQLSchemas.from_discovery().build("console")
