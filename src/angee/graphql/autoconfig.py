"""Publish named GraphQL schemas alongside the generated Django apps."""

SETTINGS = {
    "COMPOSE_INTEGRATIONS:append": ["angee.graphql.sdl.SchemaIntegration"],
    "COMPOSE_EXTERNAL_ARTIFACT_ROOTS:append": ["schemas"],
    "ANGEE_GRAPHQL_RELATED_COUNTS": [],
}
