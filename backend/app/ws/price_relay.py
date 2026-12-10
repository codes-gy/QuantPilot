"""시세 틱을 앱 WebSocket(/ws/live)으로 전달하는 릴레이 (API 프로세스에서 lifespan 동안 실행).

ingestor가 Redis로 발행하는 틱을 패턴 구독으로 받아, 종목별로 interval 동안 가장 최근 틱 하나만
broadcast한다. 틱은 초당 수십 건 들어올 수 있지만 화면에는 최신가만 의미가 있어서, 중간 틱은 버린다
(전송 빈도: 종목당 interval마다 최대 1건). 알림 릴레이(notification.redis_channel)와 같이 Pub/Sub이라
API 재시작 중의 틱은 유실된다 — 다음 틱이 곧 온다.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable

from app.core.logging import get_logger
from app.core.metrics import metrics

logger = get_logger(__name__)

_RECONNECT_DELAY_SECONDS = 2.0


def price_payload(tick: dict) -> dict:
    return {
        "type": "price",
        "asset_class": tick["asset_class"],
        "symbol": tick["symbol"],
        "price": tick["price"],
        "volume": tick.get("volume"),
        "timestamp": tick.get("timestamp"),
    }


class LatestTickCoalescer:
    """(자산군, 종목)별 가장 최근 틱만 들고 있다가 drain() 때 한 번에 내준다."""

    def __init__(self) -> None:
        self._pending: dict[tuple[str, str], dict] = {}
        self.dropped = 0

    def offer(self, tick: dict) -> None:
        symbol, asset_class, price = tick.get("symbol"), tick.get("asset_class"), tick.get("price")
        if not isinstance(symbol, str) or not isinstance(asset_class, str) or not isinstance(price, int | float):
            self.dropped += 1
            return
        self._pending[(asset_class, symbol)] = tick

    def drain(self) -> list[dict]:
        pending, self._pending = self._pending, {}
        return list(pending.values())


async def collect_ticks(ticks: AsyncIterator[dict], coalescer: LatestTickCoalescer) -> None:
    async for tick in ticks:
        metrics.inc("price_ticks_received_total")
        coalescer.offer(tick)


async def flush_ticks(
    coalescer: LatestTickCoalescer,
    broadcast: Callable[[dict], Awaitable[None]],
    *,
    interval: float,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    while True:
        await sleep(interval)
        for tick in coalescer.drain():
            try:
                await broadcast(price_payload(tick))
                metrics.inc("price_ticks_sent_total")
            except Exception:
                logger.exception("failed to broadcast price tick for %s", tick.get("symbol"))


async def run_price_relay(broadcast: Callable[[dict], Awaitable[None]], *, interval: float) -> None:
    """API 프로세스 수명 동안 도는 릴레이. Redis 연결이 끊기면 잠시 뒤 다시 구독한다."""
    from app.features.market_data.factory import get_price_cache

    coalescer = LatestTickCoalescer()
    flusher = asyncio.create_task(flush_ticks(coalescer, broadcast, interval=interval))
    try:
        while True:
            try:
                await collect_ticks(get_price_cache().subscribe_all(), coalescer)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("price relay lost its Redis subscription; retrying")
            await asyncio.sleep(_RECONNECT_DELAY_SECONDS)
    finally:
        flusher.cancel()
