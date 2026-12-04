"""Historical decision reminder task import."""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from angee.decisions_celery.tasks import remind_due as remind_due


def __getattr__(name: str) -> Any:
    if name == "remind_due":
        from angee.decisions_celery.tasks import remind_due

        return remind_due
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
