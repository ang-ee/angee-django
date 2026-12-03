"""Install the resource suite's seed model with Django's native test app config."""

from django.apps import AppConfig


class ResourceProbeConfig(AppConfig):
    name = "angee.resources.tests"
    label = "resources_testing"
