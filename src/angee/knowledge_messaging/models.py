"""Comments on knowledge pages: each page keeps its own discussion thread."""

from django_compose.models import Composable

from angee.messaging.models import ThreadedModelMixin


class Page(ThreadedModelMixin, Composable, extends="knowledge.Page"):
    """Give every page messaging's comment thread, admitted by the page's own permissions.

    The page's ``read``, ``comment`` and ``write`` read, post and moderate
    (``ThreadedModelMixin``'s defaults), and this addon's ``permissions.extends.zed``
    lends them to the thread, its messages and their parts. ``knowledge.Page`` is
    the topmost REBAC-typed model of its family, so a markdown page shares it.
    """

    class Meta:
        """The thread is a reverse relation: no database column."""

        abstract = True
