"""PriceCachePort 포트의 Redis 구현체.

키 포맷(`price:{asset_class}:{symbol}`, `channel:price:{asset_class}:{symbol}`)이
이 파일 한 곳에만 정의되어 있어야 한다 — 다른 모듈은 PriceCachePort 인터페이스로만
접근한다.
"""

import json
from collections.abc import AsyncIterator

from app.db.redis import get_redis
from app.features.broker.base import AssetClass, Tick
from app.features.market_data.ports import PriceCachePort

_TICK_TTL_SECONDS = 30


def _price_key(asset_class: AssetClass, symbol: str) -> str:
    return f"price:{asset_class.value}:{symbol}"


_CHANNEL_PREFIX = "channel:price:"


def _channel(asset_class: AssetClass, symbol: str) -> str:
    return f"{_CHANNEL_PREFIX}{asset_class.value}:{symbol}"


class RedisPriceCache(PriceCachePort):
    async def cache_tick(self, asset_class: AssetClass, tick: Tick) -> None:
        redis = get_redis()
        payload = json.dumps(
            {
                "symbol": tick.symbol,
                "price": tick.price,
                "volume": tick.volume,
                "timestamp": tick.timestamp,
            }
        )
        key = _price_key(asset_class, tick.symbol)
        await redis.set(key, payload, ex=_TICK_TTL_SECONDS)
        await redis.publish(_channel(asset_class, tick.symbol), payload)

    async def get_latest_price(self, asset_class: AssetClass, symbol: str) -> float | None:
        redis = get_redis()
        raw = await redis.get(_price_key(asset_class, symbol))
        if raw is None:
            return None
        return json.loads(raw)["price"]

    async def subscribe(self, asset_class: AssetClass, symbols: list[str]) -> AsyncIterator[dict]:
        """strategy/runner.py가 사용하는 pub/sub 구독 — Redis pub/sub 메시지 봉투를
        여기서 걷어내고 순수 데이터 dict만 yield해, 호출부가 Redis를 몰라도 되게 한다.
        """
        redis = get_redis()
        pubsub = redis.pubsub()
        try:
            await pubsub.subscribe(*[_channel(asset_class, s) for s in symbols])
            async for message in pubsub.listen():
                if message["type"] != "message":
                    continue
                yield json.loads(message["data"])
        finally:
            # 러너는 주기마다 구독을 새로 만든다. 닫지 않으면 그때마다 연결이 하나씩 남는다.
            await pubsub.aclose()

    async def subscribe_all(self) -> AsyncIterator[dict]:
        """모든 자산군·종목의 틱을 패턴 구독으로 받는다 (API 프로세스의 앱 WebSocket 릴레이용).
        채널 이름에서 자산군을 읽어 "asset_class"를 붙여 yield한다.
        """
        redis = get_redis()
        pubsub = redis.pubsub()
        try:
            await pubsub.psubscribe(f"{_CHANNEL_PREFIX}*")
            async for message in pubsub.listen():
                if message["type"] != "pmessage":
                    continue
                asset_class = message["channel"][len(_CHANNEL_PREFIX):].split(":", 1)[0]
                try:
                    data = json.loads(message["data"])
                except (TypeError, ValueError):
                    continue
                if isinstance(data, dict):
                    yield {"asset_class": asset_class, **data}
        finally:
            await pubsub.aclose()
