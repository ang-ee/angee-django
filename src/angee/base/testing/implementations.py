"""Deterministic implementation choices for field and schema tests."""

from pydantic import BaseModel, Field

from angee.base.implementations import ImplBase


class BaseImplementation(ImplBase):
    registry_setting = "ANGEE_TEST_IMPLS"
    key = "base"
    label = "Base"
    category = "demo"
    defaults = {
        "authorize_endpoint": "https://base/authorize",
        "token_endpoint": "https://base/token",
    }


class ScalarConfig(BaseModel):
    endpoint: str = Field(default="https://example.test", description="Service endpoint.")
    retries: int


class TypedImplementation(BaseImplementation):
    key = "typed"
    config_model = ScalarConfig
