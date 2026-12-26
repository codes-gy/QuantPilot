"""시세 캐시와 과거 시세 어댑터 조립 지점."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.features.broker.base import AssetClass
from app.features.market_data.candle_cache import CachedCandleSource
from app.features.market_data.ports import HistoricalPriceSource, PriceCachePort
from app.features.market_data.redis_cache import RedisPriceCache
from app.features.market_data.upbit_candles import UpbitCandleSource

# 과거 시세를 구할 수 있는 자산군. KIS 기간별 시세는 실계좌 앱키가 있어야 확인할 수 있어 아직
# 구현하지 않았다. 추가할 때는 HistoricalPriceSource를 구현해 아래 함수에서 골라 준다.
HISTORICAL_ASSET_CLASSES = frozenset({AssetClass.CRYPTO})


def get_price_cache() -> PriceCachePort:
    return RedisPriceCache()


def get_historical_price_source(db: AsyncSession) -> HistoricalPriceSource:
    return CachedCandleSource(db, UpbitCandleSource())
