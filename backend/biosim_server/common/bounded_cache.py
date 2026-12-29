"""A size- and time-bounded in-process cache for keys a caller gets to choose.

``simulators/cache.SimulatorsCache`` holds a fixed set of keys, so it needs no
size limit. A cache keyed by a simulator ID or a run ID from an anonymous request
does: without one, the caller decides how much memory it takes. This one evicts
the least recently used entry once either bound is passed:

* ``max_entries`` bounds the number of keys;
* ``max_weight`` bounds the sum of the weights given to ``put`` (the size of each
  value as JSON, for the caches here). Entries differ in size by a factor of a
  thousand, so a count alone would not bound memory.

A value is served for ``ttl_seconds`` after it was stored. A hit does not extend
that, so a busy key is still refreshed. Everything runs on one event loop and no
method awaits, so there is no lock.
"""

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

ValueT = TypeVar("ValueT")


@dataclass(frozen=True)
class _Entry(Generic[ValueT]):
    value: ValueT
    expires_at: float
    weight: int


class BoundedTTLCache(Generic[ValueT]):
    """Least-recently-used eviction, a fixed time to live, and an optional weight bound.

    ``clock`` is injectable so expiry is tested without sleeping.
    """

    def __init__(
        self,
        *,
        max_entries: int,
        ttl_seconds: float,
        max_weight: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_entries = max_entries
        self._max_weight = max_weight
        self._ttl_seconds = ttl_seconds
        self._now = clock
        self._entries: OrderedDict[str, _Entry[ValueT]] = OrderedDict()
        self._weight = 0

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, key: str) -> ValueT | None:
        """The live value under ``key``, or ``None`` when there is none."""
        entry = self._entries.get(key)
        if entry is None:
            return None
        if self._now() >= entry.expires_at:
            self.discard(key)
            return None
        self._entries.move_to_end(key)
        return entry.value

    def put(self, key: str, value: ValueT, *, weight: int = 0) -> None:
        """Store ``value``, evicting the least recently used entries to make room.

        A value heavier than the whole cache is not stored: making room for it
        would empty the cache and still not fit.
        """
        self.discard(key)
        if self._max_weight is not None and weight > self._max_weight:
            return
        self._entries[key] = _Entry(value=value, expires_at=self._now() + self._ttl_seconds, weight=weight)
        self._weight += weight
        while len(self._entries) > self._max_entries or (
            self._max_weight is not None and self._weight > self._max_weight
        ):
            self.discard(next(iter(self._entries)))

    def discard(self, key: str) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._weight -= entry.weight

    def clear(self) -> None:
        self._entries.clear()
        self._weight = 0
