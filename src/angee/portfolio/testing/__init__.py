"""Reusable concrete portfolio composition for source-addon test suites.

Import ``angee.portfolio.testing.models`` from a test app’s model module
during Django app population, with source addons and dependencies installed.
All concrete relation targets must be registered before ready hooks run.
Production settings and serving code must not depend on this test support.
"""
