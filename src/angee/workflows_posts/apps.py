"""Django identity of the posts workflow steps addon."""

from django.apps import AppConfig


class WorkflowsPostsConfig(AppConfig):
    """Name the addon readably: its steps are grouped under this name in Studio."""

    name = "angee.workflows_posts"
    verbose_name = "Posts"
