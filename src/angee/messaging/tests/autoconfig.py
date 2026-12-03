"""Declare the live backend fixture before composed channel choices are bound."""

SETTINGS = {"ANGEE_CHANNEL_BACKEND_CLASSES.fake_live": "angee.messaging.testing.pairing.FakePairingBackend"}
