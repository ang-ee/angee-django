"""Register connection test adapters as closed model choices before population."""

CONNECTION_CLASSES = {
    "connection": "angee.integrate.testing.adapters.ConnectionAdapter",
    "live": "angee.integrate.testing.adapters.LiveConnectionAdapter",
}

SETTINGS = {
    "ANGEE_TEST_CONNECTION_CLASSES": CONNECTION_CLASSES,
    "ANGEE_CHANNEL_BACKEND_CLASSES.fake_live": "angee.integrate.testing.live.FakeLiveChannelBackend",
}
