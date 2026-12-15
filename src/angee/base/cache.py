"""Fixed-window counters on Django cache backends."""

from time import time

from django.core.cache.backends.base import BaseCache


def increment_window(cache: BaseCache, key: str, *, timeout: int) -> int:
    """Count this request in its time bucket. Retry one eviction between add and incr."""
    bucket = f"{key}:{int(time()) // timeout}"
    retry = True
    while True:
        if cache.add(bucket, 1, timeout=timeout):
            return 1
        try:
            return int(cache.incr(bucket))
        except ValueError:
            if not retry:
                raise
            retry = False
