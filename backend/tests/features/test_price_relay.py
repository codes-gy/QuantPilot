"""시세 틱을 앱 WebSocket(/ws/live)까지 전달하는 릴레이 테스트 (4차 과제).

ingestor는 틱마다 Redis `channel:price:{asset_class}:{symbol}`로 발행한다. 지금까지는 strategy-runner만
구독했고 앱으로는 전달되지 않았다. API 프로세스의 릴레이가 패턴 구독으로 받아, 종목별로 interval 동안
가장 최근 틱 하나만 broadcast한다 (전송 빈도 제한: 종목당 interval마다 최대 1건).
"""

import asyncio
import json
import os

import pytest

from app.ws.price_relay import LatestTickCoalescer, collect_ticks, flush_ticks, price_payload


def _tick(symbol: str, price: float, asset_class: str = "kr_stock") -> dict:
    return {"asset_class": asset_class, "symbol": symbol, "price": price, "volume": 1.0, "timestamp": 1.0}


def test_payload_is_tagged_as_price_for_the_app():
    assert price_payload(_tick("005930", 70_000)) == {
        "type": "price", "asset_class": "kr_stock", "symbol": "005930", "price": 70_000, "volume": 1.0,
        "timestamp": 1.0,
    }


def test_coalescer_keeps_only_the_latest_tick_per_symbol():
    c = LatestTickCoalescer()
    for i in range(100):
        c.offer(_tick("005930", 70_000 + i))
    c.offer(_tick("KRW-BTC", 1.0, "crypto"))
    c.offer(_tick("KRW-BTC", 2.0, "crypto"))
    drained = c.drain()
    assert sorted((t["symbol"], t["price"]) for t in drained) == [("005930", 70_099), ("KRW-BTC", 2.0)]
    assert c.drain() == []


def test_coalescer_drops_malformed_ticks():
    c = LatestTickCoalescer()
    c.offer({"symbol": "005930"})  # price 없음
    c.offer({"price": 1, "asset_class": "kr_stock"})  # symbol 없음
    c.offer({"asset_class": "kr_stock", "symbol": "005930", "price": "abc"})
    assert c.drain() == []
    assert c.dropped == 3


async def test_collect_feeds_the_coalescer():
    async def ticks():
        yield _tick("005930", 1)
        yield _tick("005930", 2)

    c = LatestTickCoalescer()
    await collect_ticks(ticks(), c)
    assert [t["price"] for t in c.drain()] == [2]


async def test_flush_sends_at_most_one_message_per_symbol_per_interval():
    """틱 300개(3종목 x 100)가 한 interval 안에 들어와도 broadcast는 3건이다."""
    c = LatestTickCoalescer()
    sent: list[dict] = []
    slept: list[float] = []

    async def broadcast(payload: dict) -> None:
        sent.append(payload)

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 1:
            for i in range(100):
                for symbol in ("005930", "000660", "035720"):
                    c.offer(_tick(symbol, i))
        elif len(slept) >= 3:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await flush_ticks(c, broadcast, interval=0.5, sleep=fake_sleep)

    assert slept[:2] == [0.5, 0.5]
    assert len(sent) == 3
    assert {p["symbol"] for p in sent} == {"005930", "000660", "035720"}
    assert all(p["price"] == 99 and p["type"] == "price" for p in sent)


async def test_broadcast_failure_does_not_stop_the_flush_loop():
    c = LatestTickCoalescer()
    calls = 0

    async def broadcast(payload: dict) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("client gone")

    rounds = 0

    async def fake_sleep(seconds: float) -> None:
        nonlocal rounds
        rounds += 1
        c.offer(_tick("005930", rounds))
        if rounds >= 3:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await flush_ticks(c, broadcast, interval=0.1, sleep=fake_sleep)
    assert calls == 2


@pytest.mark.skipif(not os.environ.get("QUANTPILOT_TEST_REDIS_URL"), reason="needs QUANTPILOT_TEST_REDIS_URL")
async def test_ticks_published_by_the_ingestor_reach_the_relay_through_real_redis(monkeypatch):
    from redis.asyncio import Redis

    from app.features.broker.base import AssetClass, Tick
    from app.features.market_data import redis_cache

    redis = Redis.from_url(os.environ["QUANTPILOT_TEST_REDIS_URL"], decode_responses=True)
    monkeypatch.setattr(redis_cache, "get_redis", lambda: redis)
    cache = redis_cache.RedisPriceCache()
    received: list[dict] = []

    async def consume():
        async for tick in cache.subscribe_all():
            received.append(tick)
            if len(received) == 2:
                return

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.3)  # 구독이 붙을 때까지
    await cache.cache_tick(AssetClass.KR_STOCK, Tick(symbol="005930", price=70_000, volume=3, timestamp=1.5))
    await cache.cache_tick(AssetClass.CRYPTO, Tick(symbol="KRW-BTC", price=1e8, volume=0.1, timestamp=2.5))
    await asyncio.wait_for(task, 5)
    await redis.aclose()

    assert received == [
        {"asset_class": "kr_stock", "symbol": "005930", "price": 70_000, "volume": 3, "timestamp": 1.5},
        {"asset_class": "crypto", "symbol": "KRW-BTC", "price": 1e8, "volume": 0.1, "timestamp": 2.5},
    ]
    json.dumps(received)  # 그대로 WebSocket으로 보낼 수 있어야 한다


@pytest.mark.skipif(not os.environ.get("QUANTPILOT_TEST_REDIS_URL"), reason="needs QUANTPILOT_TEST_REDIS_URL")
def test_ingestor_ticks_reach_app_websocket_with_rate_limit(monkeypatch):
    """ingestor가 발행한 틱 50개가 실제 FastAPI 앱의 /ws/live까지 오되, 종목당 최신가 위주로 몇 건만 온다."""
    import time

    from fastapi.testclient import TestClient
    from redis import Redis as SyncRedis

    from app.core.config import get_settings
    from app.core.security import create_access_token
    from app.db.redis import get_redis
    from app.features.notification.redis_channel import NOTIFICATION_CHANNEL

    url = os.environ["QUANTPILOT_TEST_REDIS_URL"]
    monkeypatch.setattr(get_settings(), "redis_url", url)
    monkeypatch.setattr(get_settings(), "price_relay_interval_seconds", 0.5)
    get_redis.cache_clear()
    from app.main import app

    publisher = SyncRedis.from_url(url, decode_responses=True)
    try:
        with TestClient(app) as client:
            with client.websocket_connect(f"/ws/live?token={create_access_token('tester')}") as ws:
                deadline = time.monotonic() + 5
                while publisher.pubsub_numpat() < 1 or publisher.pubsub_numsub(NOTIFICATION_CHANNEL)[0][1] < 1:
                    assert time.monotonic() < deadline, "relays never subscribed"
                    time.sleep(0.05)
                for i in range(50):
                    publisher.publish(
                        "channel:price:kr_stock:005930",
                        json.dumps({"symbol": "005930", "price": 70_000 + i, "volume": 1, "timestamp": i}),
                    )
                time.sleep(1.2)  # 최소 두 번의 flush
                publisher.publish(NOTIFICATION_CHANNEL, json.dumps({"type": "sentinel", "message": "end"}))

                prices = []
                while True:
                    message = ws.receive_json()
                    if message["type"] == "sentinel":
                        break
                    prices.append(message)
    finally:
        publisher.close()
        get_redis.cache_clear()

    assert 1 <= len(prices) <= 2, prices
    assert all(p["type"] == "price" and p["symbol"] == "005930" and p["asset_class"] == "kr_stock" for p in prices)
    assert prices[-1]["price"] == 70_049


@pytest.mark.skipif(not os.environ.get("QUANTPILOT_TEST_REDIS_URL"), reason="needs QUANTPILOT_TEST_REDIS_URL")
@pytest.mark.parametrize("ending", ["timeout", "aclose"])
async def test_runner_subscription_returns_its_connection(monkeypatch, ending):
    """러너는 30초마다 구독을 새로 만든다. 끝난 구독이 연결을 돌려주지 않으면 Redis 연결이 계속 쌓인다."""
    from redis.asyncio import Redis

    from app.features.broker.base import AssetClass, Tick
    from app.features.market_data import redis_cache

    redis = Redis.from_url(os.environ["QUANTPILOT_TEST_REDIS_URL"], decode_responses=True)
    monkeypatch.setattr(redis_cache, "get_redis", lambda: redis)
    cache = redis_cache.RedisPriceCache()
    channel = redis_cache._channel(AssetClass.KR_STOCK, "LEAKTEST")

    for _ in range(3):
        subscription = cache.subscribe(AssetClass.KR_STOCK, ["LEAKTEST"])
        if ending == "timeout":  # 러너의 주기 끝: 다음 틱을 기다리다 취소된다
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(anext(subscription), 0.2)
        else:
            waiting = asyncio.create_task(anext(subscription))
            await asyncio.sleep(0.2)
            await cache.cache_tick(AssetClass.KR_STOCK, Tick(symbol="LEAKTEST", price=1, volume=1, timestamp=1))
            assert (await asyncio.wait_for(waiting, 5))["price"] == 1
        await subscription.aclose()

    subscribers = dict(await redis.pubsub_numsub(channel))[channel]
    await redis.aclose()
    assert subscribers == 0
