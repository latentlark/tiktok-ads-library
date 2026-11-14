"""421 'system busy' handling: backoff with jitter, one request per IP, rotation, deferred retry queue."""
import asyncio

import pytest

from src import eu_library as EU


@pytest.fixture(autouse=True)
def fast_sleep(monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr(EU.asyncio, 'sleep', lambda *_a, **_k: real(0))


def test_backoff_bounds():
    for i in range(8):
        v = EU.backoff(i, 1.0, 8.0)
        assert 0.5 * min(8, 2 ** i) <= v < 1.5 * min(8, 2 ** i)


class FakeSession:
    def __init__(self, busy_ids, busy_times=1, factory=True):
        self.busy = {i: busy_times for i in busy_ids}
        self.factory = (lambda: None) if factory else None
        self.c = object()
        self.calls = []
        self.inflight = 0
        self.max_inflight = 0
        self.rotations = 0

    async def details(self, ad_id, retries=4):
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            self.calls.append((ad_id, retries))
            await asyncio.sleep(0)
            if self.busy.get(ad_id, 0) > 0:
                self.busy[ad_id] -= 1
                raise EU.Busy('421')
            return {'id': ad_id}
        finally:
            self.inflight -= 1

    async def rotate(self, stale):
        self.rotations += 1


def test_first_pass_defers_busy_and_skips_search_session():
    search = FakeSession([])
    d1, d2 = FakeSession(['a', 'c']), FakeSession(['a', 'c'])
    pool = EU.SessionPool([search, d1, d2])
    got = asyncio.run(pool.details_many(['a', 'b', 'c', 'd', 'b']))
    assert not search.calls  # searches keep their own IP
    assert set(got) == {'a', 'b', 'c', 'd'}  # duplicates fetched once
    assert max(d1.max_inflight, d2.max_inflight) == 1  # one request in flight per IP
    assert all(r == EU.DETAIL_FIRST_TRIES for s in (d1, d2) for _, r in s.calls)
    busy = {i for i, v in got.items() if isinstance(v, Exception)}
    assert busy and pool.deferred == busy


def test_deferred_retry_recovers_with_rotation():
    d1 = FakeSession(['x', 'y'], busy_times=1)
    pool = EU.SessionPool([FakeSession([]), d1])
    first = asyncio.run(pool.details_many(['x', 'y', 'z']))
    assert isinstance(first['x'], Exception) and isinstance(first['y'], Exception)
    got = asyncio.run(pool.retry_deferred())
    assert all(isinstance(v, dict) for v in got.values()) and set(got) == {'x', 'y'}
    assert d1.rotations == 1 and not pool.deferred and pool.stats['retryOk'] == 2


def test_deadline_stops_new_work():
    import time
    d1 = FakeSession([])
    pool = EU.SessionPool([d1])
    got = asyncio.run(pool.details_many(['a', 'b'], deadline=time.time() - 1))
    assert got == {} and not d1.calls
