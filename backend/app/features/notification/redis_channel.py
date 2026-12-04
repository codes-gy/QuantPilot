"""프로세스 간 알림 전달: Redis Pub/Sub.

알림은 주로 Celery 워커(주문 체결/거부, 일일 손실 한도)에서 생기지만, 앱과의 WebSocket 연결은
API 프로세스의 ws_manager에만 있다. 그래서 모든 프로세스는 이 채널로 Redis에 발행만 하고,
API 프로세스의 릴레이(run_notification_relay)가 구독해 연결된 앱으로 broadcast한다.

Pub/Sub은 발행 시점에 구독자가 없으면 메시지가 사라진다 (API가 재시작 중이면 그 사이 알림은
유실된다). 알림은 "빨리 알려 주기" 용도이고, 주문·포지션의 기준 기록은 DB에 있다.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable

from app.core.logging import get_logger
from app.db.redis import get_redis as _default_get_redis
from app.features.notification.ports import NotificationChannel

logger = get_logger(__name__)

NOTIFICATION_CHANNEL = "channel:notifications"
_RECONNECT_DELAY_SECONDS = 2.0


class RedisPubSubChannel(NotificationChannel):
    def __init__(self, get_redis: Callable = _default_get_redis) -> None:
        self._get_redis = get_redis

    async def send(self, event_type: str, message: str) -> None:
        # 알림 실패가 호출부(주문 처리, 리스크 처리)를 멈추면 안 된다 — 기록만 남긴다.
        try:
            await self._get_redis().publish(
                NOTIFICATION_CHANNEL, json.dumps({"type": event_type, "message": message})
            )
        except Exception:
            logger.exception("failed to publish notification %s: %s", event_type, message)
            return
        logger.info("notification published: %s - %s", event_type, message)


async def relay_notifications(
    messages: AsyncIterator[dict], broadcast: Callable[[dict], Awaitable[None]]
) -> None:
    """Redis pub/sub 메시지를 앱 WebSocket 페이로드({"type", "message"})로 바꿔 broadcast한다."""
    async for message in messages:
        if message.get("type") != "message":
            continue
        try:
            payload = json.loads(message["data"])
        except (TypeError, ValueError):
            logger.warning("dropping malformed notification: %r", message.get("data"))
            continue
        if not isinstance(payload, dict) or "type" not in payload:
            continue
        await broadcast(payload)


async def run_notification_relay(broadcast: Callable[[dict], Awaitable[None]]) -> None:
    """API 프로세스 수명 동안 도는 릴레이. Redis 연결이 끊기면 잠시 뒤 다시 구독한다."""
    while True:
        pubsub = _default_get_redis().pubsub()
        try:
            await pubsub.subscribe(NOTIFICATION_CHANNEL)
            await relay_notifications(pubsub.listen(), broadcast)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("notification relay lost its Redis subscription; retrying")
        finally:
            try:
                await pubsub.aclose()
            except Exception:
                pass
        await asyncio.sleep(_RECONNECT_DELAY_SECONDS)
