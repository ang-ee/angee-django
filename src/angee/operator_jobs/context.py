"""Cache requirements for the Workers page at server startup."""

import logging
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager

from django.core.cache import DEFAULT_CACHE_ALIAS, caches
from django.core.cache.backends.dummy import DummyCache
from django.core.cache.backends.locmem import LocMemCache


@contextmanager
def command_context(command: str, argv: Sequence[str], options: Mapping[str, object]) -> Iterator[None]:
    """Warn before serve starts multiple processes, including automatic worker sizing."""
    if command == "serve":
        backend = caches[DEFAULT_CACHE_ALIAS]
        if isinstance(backend, DummyCache) or (options["workers"] != 1 and isinstance(backend, LocMemCache)):
            logging.getLogger(__name__).warning(
                "Operator Workers needs a shared default cache for samples and collection leases. "
                "Replace %s with a shared backend such as Redis.",
                type(backend).__name__,
            )
    yield
