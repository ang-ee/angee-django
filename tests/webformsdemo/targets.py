"""Test-only response targets declared by the webforms consumer fixture."""

from typing import Any

from django.apps import apps
from pydantic import BaseModel

from angee.webforms.targets import DeliveryRefused, FormTarget


class TagNaming(BaseModel):
    """How the tag target names what it makes."""

    prefix: str = ""


class TagTarget(FormTarget):
    """A target that makes one tag named after the respondent."""

    key = "tag"
    config_model = TagNaming

    def permits(self, actor: Any) -> bool:
        tag = apps.get_model("tags", "Tag")(name="A tag this target would make")
        return bool(tag.with_actor(actor).has_access("create"))

    def deliver(self, response: Any) -> Any:
        return apps.get_model("tags", "Tag").objects.create(name=self.config.prefix + response.answers["name"])


class FailingTarget(FormTarget):
    """A target that fails after writing, with a message that quotes an answer."""

    key = "failing"

    def permits(self, actor: Any) -> bool:
        return False

    def deliver(self, response: Any) -> Any:
        apps.get_model("tags", "Tag").objects.create(name="left behind?")
        raise RuntimeError(f"Could not file {response.answers['email']}.")


class RefusingTarget(FormTarget):
    """A target whose owner refuses the response as it is."""

    key = "refusing"

    def permits(self, actor: Any) -> bool:
        return False

    def deliver(self, response: Any) -> Any:
        raise DeliveryRefused("unknown_size")
