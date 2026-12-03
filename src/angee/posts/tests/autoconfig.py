"""Register the fixture backend before the composed feed field builds its choices."""

SETTINGS = {"ANGEE_POSTS_FEED_BACKEND_CLASSES.stub": "angee.posts.tests.backends.StubFeedBackend"}
