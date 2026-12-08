"""
In-process cache with a time limit and a size limit (no Redis needed for one instance).

Requests run on a thread pool, so access is locked. `generation` closes a race: a search
that started before a product was changed must not cache its old results afterwards.
"""

import hashlib
import json
import threading
import time
from collections import OrderedDict
from typing import Any, Optional


class InMemoryCache:
    def __init__(self, default_ttl: int = 300, max_entries: int = 1000):
        self._cache: "OrderedDict[str, tuple[float, Any]]" = OrderedDict()
        self._lock = threading.Lock()
        self.default_ttl = default_ttl
        self.max_entries = max_entries
        self.generation = 0  # bumped by every invalidation

    def get(self, key: str) -> Optional[Any]:
        with self._lock:
            item = self._cache.get(key)
            if item is None:
                return None
            if time.time() > item[0]:
                del self._cache[key]
                return None
            self._cache.move_to_end(key)
            return item[1]

    def set(self, key: str, value: Any, ttl: Optional[int] = None, generation: Optional[int] = None) -> None:
        """Pass the `generation` read before computing `value`: if anything was
        invalidated in between, the value is stale and is not stored."""
        with self._lock:
            if generation is not None and generation != self.generation:
                return
            self._cache[key] = (time.time() + (ttl or self.default_ttl), value)
            self._cache.move_to_end(key)
            while len(self._cache) > self.max_entries:
                self._cache.popitem(last=False)  # least recently used

    def delete(self, key: str) -> None:
        with self._lock:
            self.generation += 1
            self._cache.pop(key, None)

    def delete_prefix(self, prefix: str) -> int:
        """Remove every key starting with `prefix`. Returns count removed."""
        with self._lock:
            self.generation += 1
            keys = [k for k in self._cache if k.startswith(prefix)]
            for key in keys:
                del self._cache[key]
            return len(keys)

    def clear(self) -> None:
        with self._lock:
            self.generation += 1
            self._cache.clear()


cache = InMemoryCache(default_ttl=300)


def cache_key(*args, **kwargs) -> str:
    """Generate a cache key from arguments."""
    key_data = json.dumps({"args": args, "kwargs": kwargs}, sort_keys=True, default=str)
    return hashlib.md5(key_data.encode()).hexdigest()
