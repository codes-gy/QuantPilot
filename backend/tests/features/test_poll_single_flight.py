"""체결 확인 폴링 task가 겹쳐 실행되지 않는지 (M3의 1차 방어: Redis 단일 실행 락).

2차 방어(주문 행 조건부 갱신)는 test_order_execution_facade.py와 tests/db/test_fill_polling_race_db.py에 있다.
"""

import asyncio
import os

import pytest

from app.features.trading import tasks


class FakeRedis:
    """SET NX EX와 락 해제용 EVAL(값이 같을 때만 삭제)만 흉내 낸다."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def eval(self, script, numkeys, key, token):
        if self.store.get(key) == token:
            del self.store[key]
            return 1
        return 0


@pytest.fixture
def fake_redis(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(tasks, "get_redis", lambda: redis)
    return redis


async def test_second_poll_skips_while_first_is_running(fake_redis, monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow_poll() -> int:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return 3

    monkeypatch.setattr(tasks, "_poll_pending_order_fills", slow_poll)

    first = asyncio.create_task(tasks._poll_pending_order_fills_single_flight())
    await started.wait()
    second = await tasks._poll_pending_order_fills_single_flight()
    release.set()

    assert second == 0  # 앞 실행이 끝나지 않았으니 건너뜀
    assert await first == 3
    assert calls == 1
    assert fake_redis.store == {}  # 끝나면 락을 푼다


async def test_lock_is_released_even_when_poll_fails(fake_redis, monkeypatch):
    async def failing_poll() -> int:
        raise RuntimeError("db down")

    monkeypatch.setattr(tasks, "_poll_pending_order_fills", failing_poll)
    with pytest.raises(RuntimeError):
        await tasks._poll_pending_order_fills_single_flight()
    assert fake_redis.store == {}


async def test_lock_owned_by_someone_else_is_not_released(fake_redis, monkeypatch):
    """TTL이 지나 다른 실행이 락을 잡았다면, 늦게 끝난 실행이 남의 락을 지우면 안 된다."""

    async def poll_that_outlives_lock() -> int:
        fake_redis.store[tasks._poll_lock_key()] = "someone-else"
        return 1

    monkeypatch.setattr(tasks, "_poll_pending_order_fills", poll_that_outlives_lock)
    await tasks._poll_pending_order_fills_single_flight()
    assert fake_redis.store[tasks._poll_lock_key()] == "someone-else"


@pytest.mark.skipif(not os.environ.get("QUANTPILOT_TEST_REDIS_URL"), reason="QUANTPILOT_TEST_REDIS_URL not set")
async def test_lock_works_against_real_redis(monkeypatch):
    from redis.asyncio import Redis

    redis = Redis.from_url(os.environ["QUANTPILOT_TEST_REDIS_URL"], decode_responses=True)
    monkeypatch.setattr(tasks, "get_redis", lambda: redis)
    await redis.delete(tasks._poll_lock_key())
    gate = asyncio.Event()

    async def slow_poll() -> int:
        await gate.wait()
        return 1

    monkeypatch.setattr(tasks, "_poll_pending_order_fills", slow_poll)
    try:
        first = asyncio.create_task(tasks._poll_pending_order_fills_single_flight())
        await asyncio.sleep(0.2)
        assert await tasks._poll_pending_order_fills_single_flight() == 0
        gate.set()
        assert await first == 1
        assert await redis.get(tasks._poll_lock_key()) is None
    finally:
        await redis.aclose()
