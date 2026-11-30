"""Post feed fixture backend with independently delivered pages."""

from typing import Any

from angee.integrate.states import StreamDefinition
from angee.integrate.streams import StreamPage
from angee.posts.backends import FeedBackend, ParsedPost


class StubFeedBackend(FeedBackend):
    """In-memory feed backend for tests; canned posts are queued per feed row.

    Registered as the ``stub`` key in the test ``ANGEE_POSTS_FEED_BACKEND_CLASSES`` so
    a ``Feed(feed_backend_class="stub")`` resolves to it. ``ParsedPost`` carries nested
    dataclasses (not JSON), so a test queues the posts through :meth:`queue` keyed by
    the feed row rather than riding them on the JSON ``config``; ``extract`` returns
    what was queued for the bound feed.
    """

    key = "stub"
    requires_connection_discovery = False
    label = "Stub"
    _posts: dict[Any, list[ParsedPost]] = {}

    @classmethod
    def queue(cls, feed: Any, posts: list[ParsedPost]) -> None:
        """Queue the posts a subsequent ``feed.sync()`` should fetch."""

        cls._posts[feed.pk] = list(posts)

    @classmethod
    def reset(cls) -> None:
        """Drop every queued post (called on fixture teardown)."""

        cls._posts.clear()

    def streams(self, *, deadline=None):
        """Expose the native independently committed feed partition."""

        return (StreamDefinition(key="activity", partition=str(self.bridge.pk)),)

    def extract(self, stream, page_bound, *, deadline=None):
        """Return one bounded deterministic page through integrate's driver."""

        posts = type(self)._posts.get(self.bridge.pk, [])
        offset = stream.cursor.get("offset", 0)
        end = offset + page_bound
        exhausted = end >= len(posts)
        return StreamPage(records=posts[offset:end], cursor={} if exhausted else {"offset": end}, exhausted=exhausted)

