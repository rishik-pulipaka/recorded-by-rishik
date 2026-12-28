"""Unit tests for the Redis cache layer and the S3 storage service."""

import pytest

from app.config import settings
from app.services import cache


@pytest.fixture(autouse=True)
def _reset_cache():
    cache.reset_for_tests()
    yield
    cache.reset_for_tests()


def test_cache_local_fallback_roundtrip(monkeypatch):
    monkeypatch.setattr(settings, "REDIS_URL", "")
    cache.set_json("k", {"a": 1}, ttl_seconds=60)
    assert cache.get_json("k") == {"a": 1}
    cache.delete("k")
    assert cache.get_json("k") is None


def test_cache_local_fallback_expires(monkeypatch):
    monkeypatch.setattr(settings, "REDIS_URL", "")
    cache.set_json("k", [1, 2], ttl_seconds=0)
    assert cache.get_json("k") is None


def test_cache_redis_backend_via_fakeredis(monkeypatch):
    import redis as redis_lib
    from fakeredis import FakeRedis

    monkeypatch.setattr(settings, "REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setattr(
        redis_lib.Redis, "from_url", classmethod(lambda cls, url, **kw: FakeRedis(decode_responses=True))
    )
    cache.set_json("rk", {"via": "redis"}, ttl_seconds=60)
    # The value must not be in the local fallback store
    assert "rk" not in cache._local
    assert cache.get_json("rk") == {"via": "redis"}


def test_cache_delete_prefix_local(monkeypatch):
    monkeypatch.setattr(settings, "REDIS_URL", "")
    cache.set_json("availability:a", 1, ttl_seconds=60)
    cache.set_json("availability:b", 2, ttl_seconds=60)
    cache.set_json("pricing:active", 3, ttl_seconds=60)
    cache.delete_prefix("availability:")
    assert cache.get_json("availability:a") is None
    assert cache.get_json("availability:b") is None
    assert cache.get_json("pricing:active") == 3


def test_cache_delete_prefix_redis(monkeypatch):
    import redis as redis_lib
    from fakeredis import FakeRedis

    fake = FakeRedis(decode_responses=True)
    monkeypatch.setattr(settings, "REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setattr(redis_lib.Redis, "from_url", classmethod(lambda cls, url, **kw: fake))
    for i in range(450):  # more than one delete batch
        cache.set_json(f"availability:{i}", i, ttl_seconds=60)
    cache.set_json("pricing:active", "keep", ttl_seconds=60)
    cache.delete_prefix("availability:")
    assert fake.keys("availability:*") == []
    assert cache.get_json("pricing:active") == "keep"


def test_cache_delete_prefix_fails_open(monkeypatch):
    import redis as redis_lib
    from fakeredis import FakeRedis

    class Broken(FakeRedis):
        def scan_iter(self, *a, **kw):
            raise redis_lib.ConnectionError("down")

    monkeypatch.setattr(settings, "REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setattr(
        redis_lib.Redis, "from_url", classmethod(lambda cls, url, **kw: Broken(decode_responses=True))
    )
    cache.delete_prefix("availability:")  # must not raise
