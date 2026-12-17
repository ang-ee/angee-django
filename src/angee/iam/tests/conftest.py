from __future__ import annotations

from typing import Any

import pytest

from angee.graphql.testing.schemas import addon_schema
from angee.iam import schema as iam_schema


@pytest.fixture
def console() -> Any:
    return addon_schema(iam_schema.schemas, "console")


@pytest.fixture
def public() -> Any:
    return addon_schema(iam_schema.schemas, "public")
