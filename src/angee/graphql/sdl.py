"""GraphQL artifacts published by django-compose after app initialization."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from django.apps.registry import Apps
    from django_compose.declarations import ModelsView
    from django_compose.model_composition import ModelComposition


class SchemaIntegration:
    """Give compose and the read-only drift check the same schema snapshot."""

    external_root = "schemas"
    phase = "ready"

    def render(self, composition: ModelComposition, models: ModelsView | Apps) -> dict[Path, bytes]:
        return self.artifacts()

    @classmethod
    def artifacts(cls) -> dict[Path, bytes]:
        from angee.graphql.data.metadata import resource_metadata
        from angee.graphql.schema import build_schema, schema_parts

        result = {}
        for name, parts in sorted(schema_parts().items()):
            schema = build_schema(name, parts=parts)
            root = Path(cls.external_root)
            result[root / f"{name}.graphql"] = schema.as_str().encode()
            resources = [resource_metadata(name, schema._schema, resource) for resource in parts["resources"]]
            metadata = {"angee": {"resources": resources}}
            result[root / f"{name}.metadata.json"] = (json.dumps(metadata, indent=2, sort_keys=True) + "\n").encode()
        return result
