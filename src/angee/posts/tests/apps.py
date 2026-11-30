"""Django app identity for the posts test settings contributor."""

from django.apps import AppConfig


class PostsFixtureConfig(AppConfig):
    """Install the test-only feed backend configuration."""

    name = "angee.posts.tests"
    label = "posts_fixture"
    requires_apps = ("angee.posts",)
