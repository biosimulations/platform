"""BoundedTTLCache: both size bounds, eviction order, and a TTL that hits do not extend."""

from biosim_server.common.bounded_cache import BoundedTTLCache


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_a_value_expires_at_its_ttl_and_a_hit_does_not_extend_it() -> None:
    clock = _Clock()
    cache: BoundedTTLCache[str] = BoundedTTLCache(max_entries=2, ttl_seconds=10, clock=clock)
    cache.put("a", "value")

    clock.now = 9.9
    assert cache.get("a") == "value"
    clock.now = 10.0
    assert cache.get("a") is None
    assert len(cache) == 0  # an expired value is dropped, not only hidden


def test_the_least_recently_used_entry_is_evicted_first() -> None:
    cache: BoundedTTLCache[str] = BoundedTTLCache(max_entries=2, ttl_seconds=10)
    cache.put("a", "1")
    cache.put("b", "2")
    cache.get("a")  # now "b" is the least recently used
    cache.put("c", "3")

    assert (cache.get("a"), cache.get("b"), cache.get("c")) == ("1", None, "3")


def test_the_weight_bound_evicts_until_the_new_value_fits() -> None:
    cache: BoundedTTLCache[str] = BoundedTTLCache(max_entries=10, ttl_seconds=10, max_weight=100)
    cache.put("a", "1", weight=40)
    cache.put("b", "2", weight=40)
    cache.put("c", "3", weight=90)

    assert (cache.get("a"), cache.get("b"), cache.get("c")) == (None, None, "3")


def test_a_value_heavier_than_the_whole_cache_is_not_stored_and_evicts_nothing() -> None:
    cache: BoundedTTLCache[str] = BoundedTTLCache(max_entries=10, ttl_seconds=10, max_weight=100)
    cache.put("a", "1", weight=40)
    cache.put("huge", "2", weight=101)

    assert (cache.get("a"), cache.get("huge")) == ("1", None)


def test_replacing_and_discarding_give_their_weight_back() -> None:
    cache: BoundedTTLCache[str] = BoundedTTLCache(max_entries=10, ttl_seconds=10, max_weight=100)
    for _ in range(5):
        cache.put("a", "1", weight=60)  # replaced, so it never counts twice
    cache.put("b", "2", weight=40)
    assert (cache.get("a"), cache.get("b")) == ("1", "2")

    cache.discard("a")
    cache.discard("a")  # a second discard must not subtract the weight again
    cache.put("c", "3", weight=60)
    assert (cache.get("b"), cache.get("c")) == ("2", "3")
