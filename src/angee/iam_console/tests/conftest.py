from __future__ import annotations

from typing import Any

import pytest

from angee.graphql.testing.schemas import addon_schema
from angee.iam import schema as iam_schema
from angee.iam_console import schema as console_schema


@pytest.fixture
def console() -> Any:
    return addon_schema(console_schema.schemas, "console", iam_schema.schemas)
