"""프로세스 간 실시간 알림 전달 테스트 (기획: 알림이 앱까지 오는 경로).

알림은 Celery 워커(주문 체결, 일일 손실 한도)에서 생기지만 앱의 WebSocket 연결은 API 프로세스에만
있다. 예전에는 워커가 자기 프로세스의 ws_manager(연결 0개)로 broadcast해서 알림이 사라졌다.
이제 모든 프로세스는 Redis Pub/Sub 채널로 발행하고, API 프로세스의 릴레이가 구독해 WebSocket으로 보낸다.
"""

import asyncio
import json
import os

import pytest

from app.features.notification import factory
from app.features.notification.redis_channel import (
    NOTIFICATION_CHANNEL,
    RedisPubSubChannel,
    relay_notifications,
)


class FakePublisher:
    def __init__(self, fail: bool = False) -> None:
        self.published: list[tuple[str, str]] = []
        self.fail = fail

    async def publish(self, channel: str, data: str) -> int:
        if self.fail:
            raise ConnectionError("redis down")
        self.published.append((channel, data))
        return 1


async def test_channel_publishes_json_to_shared_redis_channel():
    redis = FakePublisher()
    await RedisPubSubChannel(get_redis=lambda: redis).send("order_filled", "005930 buy 10")
    assert redis.published == [
        (NOTIFICATION_CHANNEL, json.dumps({"type": "order_filled", "message": "005930 buy 10"}))
    ]


async def test_publish_failure_never_breaks_the_caller():
    """알림 전송 실패가 주문 처리나 리스크 처리를 중단시키면 안 된다."""
    await RedisPubSubChannel(get_redis=lambda: FakePublisher(fail=True)).send("order_filled", "x")


async def test_relay_forwards_messages_and_skips_garbage():
    async def messages():
        yield {"type": "subscribe", "data": 1}
        yield {"type": "message", "data": json.dumps({"type": "order_filled", "message": "a"})}
        yield {"type": "message", "data": "not json"}
        yield {"type": "message", "data": json.dumps({"type": "order_rejected", "message": "b"})}

    sent: list[dict] = []

    async def broadcast(payload: dict) -> None:
        sent.append(payload)

    await relay_notifications(messages(), broadcast)
    assert sent == [{"type": "order_filled", "message": "a"}, {"type": "order_rejected", "message": "b"}]


def test_all_processes_use_the_cross_process_channel():
    channels = factory.get_notification_service()._channels
    assert [type(c) for c in channels] == [RedisPubSubChannel]


@pytest.mark.skipif(not os.environ.get("QUANTPILOT_TEST_REDIS_URL"), reason="QUANTPILOT_TEST_REDIS_URL not set")
async def test_end_to_end_through_real_redis():
    from redis.asyncio import Redis

    url = os.environ["QUANTPILOT_TEST_REDIS_URL"]
    subscriber, publisher = Redis.from_url(url, decode_responses=True), Redis.from_url(url, decode_responses=True)
    pubsub = subscriber.pubsub()
    await pubsub.subscribe(NOTIFICATION_CHANNEL)
    received: list[dict] = []
    got_one = asyncio.Event()

    async def broadcast(payload: dict) -> None:
        received.append(payload)
        got_one.set()

    relay = asyncio.create_task(relay_notifications(pubsub.listen(), broadcast))
    try:
        await RedisPubSubChannel(get_redis=lambda: publisher).send("order_filled", "KRW-BTC buy 0.001")
        await asyncio.wait_for(got_one.wait(), 5)
        assert received == [{"type": "order_filled", "message": "KRW-BTC buy 0.001"}]
    finally:
        relay.cancel()
        await pubsub.aclose()
        await subscriber.aclose()
        await publisher.aclose()


@pytest.mark.skipif(not os.environ.get("QUANTPILOT_TEST_REDIS_URL"), reason="QUANTPILOT_TEST_REDIS_URL not set")
def test_worker_notification_reaches_app_websocket_through_api(monkeypatch):
    """워커 프로세스가 발행한 알림이 API의 /ws/live에 붙은 앱까지 도착하는지 (실제 Redis, 실제 FastAPI 앱)."""
    import time

    from fastapi.testclient import TestClient
    from redis import Redis as SyncRedis

    from app.core.config import get_settings
    from app.core.security import create_access_token
    from app.db.redis import get_redis

    url = os.environ["QUANTPILOT_TEST_REDIS_URL"]
    monkeypatch.setattr(get_settings(), "redis_url", url)
    get_redis.cache_clear()
    from app.main import app

    publisher = SyncRedis.from_url(url, decode_responses=True)
    try:
        with TestClient(app) as client:
            with client.websocket_connect(f"/ws/live?token={create_access_token('tester')}") as ws:
                # 릴레이 구독이 붙을 때까지 기다린다 (구독 전 발행은 Pub/Sub 특성상 유실된다).
                deadline = time.monotonic() + 5
                while publisher.pubsub_numsub(NOTIFICATION_CHANNEL)[0][1] < 1:
                    assert time.monotonic() < deadline, "relay never subscribed"
                    time.sleep(0.05)
                # 다른 프로세스(Celery 워커)의 발행을 흉내 낸다.
                publisher.publish(
                    NOTIFICATION_CHANNEL, json.dumps({"type": "order_filled", "message": "[paper] 005930 buy 1"})
                )
                assert ws.receive_json() == {"type": "order_filled", "message": "[paper] 005930 buy 1"}
    finally:
        publisher.close()
        get_redis.cache_clear()
