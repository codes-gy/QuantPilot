"""과거 시세를 candles 테이블에 저장해 두고, 없는 구간만 거래소에서 받는 HistoricalPriceSource."""

from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.broker.base import AssetClass
from app.features.market_data.models import Candle, CandleCoverage
from app.features.market_data.ports import Bar, CandleInterval, HistoricalPriceSource

_EPOCH = datetime(1970, 1, 1)
_INSERT_CHUNK = 1_000  # asyncpg는 한 문장에 파라미터를 32,767개까지만 받는다


def utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def missing_ranges(
    start: datetime, end: datetime, covered: list[tuple[datetime, datetime]]
) -> list[tuple[datetime, datetime]]:
    """[start, end)에서 이미 받은 구간들을 뺀 나머지."""
    missing = []
    cursor = start
    for covered_start, covered_end in sorted(covered):
        if covered_start >= end:
            break
        if covered_start > cursor:
            missing.append((cursor, covered_start))
        cursor = max(cursor, covered_end)
    if cursor < end:
        missing.append((cursor, end))
    return missing


class CachedCandleSource(HistoricalPriceSource):
    def __init__(
        self, db: AsyncSession, upstream: HistoricalPriceSource, now: Callable[[], datetime] = utc_now
    ) -> None:
        self._db = db
        self._upstream = upstream
        self._now = now

    async def get_candles(
        self, asset_class: AssetClass, symbol: str, interval: CandleInterval, start: datetime, end: datetime
    ) -> list[Bar]:
        # 아직 끝나지 않은 봉은 값이 바뀌므로 쓰지도 저장하지도 않는다.
        now = self._now()
        end = min(end, now - (now - _EPOCH) % interval.delta)
        if start >= end:
            return []

        series = dict(asset_class=asset_class.value, symbol=symbol, interval=interval.value)
        covered = await self._db.execute(
            select(CandleCoverage.start_at, CandleCoverage.end_at)
            .filter_by(**series)
            .where(CandleCoverage.start_at < end, CandleCoverage.end_at > start)
        )
        gaps = missing_ranges(start, end, [(row.start_at, row.end_at) for row in covered])
        await self._db.commit()  # 느린 외부 조회 동안 트랜잭션을 열어 두지 않는다

        for gap_start, gap_end in gaps:
            bars = await self._upstream.get_candles(asset_class, symbol, interval, gap_start, gap_end)
            await self._store(series, gap_start, gap_end, bars)

        rows = await self._db.execute(
            select(Candle.timestamp, Candle.open, Candle.high, Candle.low, Candle.close, Candle.volume)
            .filter_by(**series)
            .where(Candle.timestamp >= start, Candle.timestamp < end)
            .order_by(Candle.timestamp)
        )
        return [Bar(*row) for row in rows]

    async def _store(self, series: dict, start: datetime, end: datetime, bars: list[Bar]) -> None:
        """봉과 "받은 구간" 기록을 한 트랜잭션으로 저장한다. 같은 봉이 이미 있으면 그대로 둔다."""
        values = [
            dict(series, timestamp=b.timestamp, open=b.open, high=b.high, low=b.low, close=b.close, volume=b.volume)
            for b in bars
        ]
        for i in range(0, len(values), _INSERT_CHUNK):
            await self._db.execute(
                insert(Candle).values(values[i : i + _INSERT_CHUNK]).on_conflict_do_nothing(constraint="uq_candles_bar")
            )
        self._db.add(CandleCoverage(**series, start_at=start, end_at=end))
        await self._db.commit()
