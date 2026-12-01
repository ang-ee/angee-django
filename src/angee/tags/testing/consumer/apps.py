from django.apps import AppConfig


class TagTestConsumerConfig(AppConfig):
    """Install only the consumer model contribution used by tag contracts."""

    name = "angee.tags.testing.consumer"
    label = "tags_test_consumer"
    requires_apps = ("angee.tags",)
