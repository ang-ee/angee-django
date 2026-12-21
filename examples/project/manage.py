#!/usr/bin/env python
"""Trusted system entrypoint for the Notes example's Django management commands."""

import os

from angee.server.management import execute

if __name__ == "__main__":
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")
    execute()
