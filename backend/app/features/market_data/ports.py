"""시세 캐시와 과거 시세가 의존하는 포트.

ingestor(수집), strategy-runner(소비), REST API(조회)가 모두 이 인터페이스에만
의존한다 — 지금은 Redis 구현체 하나뿐이지만, 저장소를 바꾸더라도 세 호출부 중
어느 것도 수정할 필요가 없어야 한다.
"""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from app.features.broker.base import AssetClass, Tick


class CandleInterval(StrEnum):
    M5 = "5m"
    H1 = "1h"
    D1 = "1d"

    @property
    def delta(self) -> timedelta:
        return {"5m": timedelta(minutes=5), "1h": timedelta(hours=1), "1d": timedelta(days=1)}[self.value]


@dataclass(frozen=True)
class Bar:
    """봉 하나. timestamp는 봉이 시작한 시각(UTC, 시간대 정보 없음)이다."""

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


class HistoricalPriceSource(ABC):
    @abstractmethod
    async def get_candles(
        self, asset_class: AssetClass, symbol: str, interval: CandleInterval, start: datetime, end: datetime
    ) -> list[Bar]:
        """start 이상 end 미만에 시작한 봉을 오래된 순서로 돌려준다 (UTC, 시간대 정보 없음).

        거래가 없어 거래소가 주지 않은 봉은 채우지 않고 빠진 채로 둔다. 가져오지 못하면
        HistoricalPriceError를 던진다. 일부만 가져온 결과를 돌려주지 않는다.
        """
        ...


class PriceCachePort(ABC):
    @abstractmethod
    async def cache_tick(self, asset_class: AssetClass, tick: Tick) -> None: ...

    @abstractmethod
    async def get_latest_price(self, asset_class: AssetClass, symbol: str) -> float | None: ...

    @abstractmethod
    def subscribe(self, asset_class: AssetClass, symbols: list[str]) -> AsyncIterator[dict]:
        """symbols에 대한 실시간 틱을 {"symbol", "price", "volume", "timestamp"} dict로 yield.

        여러 심볼을 동시에 구독하므로 "symbol" 필드로 어느 종목의 틱인지 구분해야 한다.
        """
        ...

    @abstractmethod
    def subscribe_all(self) -> AsyncIterator[dict]:
        """모든 종목의 틱을 {"asset_class", "symbol", "price", "volume", "timestamp"} dict로 yield."""
        ...
