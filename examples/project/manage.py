#!/usr/bin/env python
"""Command launcher for the example project."""

import os
import sys

from django_compose.management import execute


def main() -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")
    execute(sys.argv)


if __name__ == "__main__":
    main()
