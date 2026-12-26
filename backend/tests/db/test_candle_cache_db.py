"""candles 테이블 캐시를 실제 Postgres로 확인한다. 실행 조건은 test_trading_mode_db.py와 같다."""

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.exceptions import HistoricalPriceError
from app.features.broker.base import AssetClass
from app.features.market_data.candle_cache import CachedCandleSource
from app.features.market_data.ports import Bar, CandleInterval, HistoricalPriceSource
from tests.db.test_trading_mode_db import DB_URL, _alembic, _ok, _reset_to_initial_schema, _sql

pytestmark = pytest.mark.skipif(not DB_URL, reason="QUANTPILOT_TEST_DATABASE_URL not set (needs a throwaway Postgres)")

T0 = datetime(2026, 1, 1)
HOUR = timedelta(hours=1)


class FakeUpstream(HistoricalPriceSource):
    def __init__(self, delay: float = 0) -> None:
        self.calls: list[tuple[int, int]] = []
        self.fail = False
        self._delay = delay

    async def get_candles(self, asset_class, symbol, interval, start, end) -> list[Bar]:
        await asyncio.sleep(self._delay)
        if self.fail:
            raise HistoricalPriceError("down")
        first, last = int((start - T0) / HOUR), int((end - T0) / HOUR)
        self.calls.append((first, last))
        return [Bar(T0 + HOUR * h, 100 + h, 101 + h, 99 + h, 100.5 + h, 1) for h in range(first, last)]


@pytest.fixture
async def engine():
    await _reset_to_initial_schema()
    _ok(_alembic("upgrade", "head"))
    engine = create_async_engine(DB_URL)
    yield engine
    await engine.dispose()


async def _read(engine, upstream, first: int, last: int, now: datetime = T0 + HOUR * 10_000, symbol="KRW-BTC"):
    async with AsyncSession(engine) as db:
        source = CachedCandleSource(db, upstream, now=lambda: now)
        bars = await source.get_candles(
            AssetClass.CRYPTO, symbol, CandleInterval.H1, T0 + HOUR * first, T0 + HOUR * last
        )
    return [int((b.timestamp - T0) / HOUR) for b in bars]


async def test_second_read_does_not_call_upstream(engine):
    upstream = FakeUpstream()
    assert await _read(engine, upstream, 0, 5) == list(range(5))
    assert await _read(engine, upstream, 1, 4) == [1, 2, 3]
    assert upstream.calls == [(0, 5)]


async def test_only_uncovered_parts_are_fetched(engine):
    upstream = FakeUpstream()
    await _read(engine, upstream, 10, 20)
    await _read(engine, upstream, 30, 40)
    upstream.calls.clear()
    assert await _read(engine, upstream, 5, 45) == list(range(5, 45))
    assert upstream.calls == [(5, 10), (20, 30), (40, 45)]


async def test_bar_still_in_progress_is_neither_returned_nor_cached(engine):
    upstream = FakeUpstream()
    now = T0 + HOUR * 3 + timedelta(minutes=30)
    assert await _read(engine, upstream, 0, 10, now=now) == [0, 1, 2]
    assert await _read(engine, upstream, 0, 5) == [0, 1, 2, 3, 4]
    assert upstream.calls == [(0, 3), (3, 5)]


async def test_failed_fetch_is_not_remembered_as_covered(engine):
    upstream = FakeUpstream()
    upstream.fail = True
    with pytest.raises(HistoricalPriceError):
        await _read(engine, upstream, 0, 3)
    upstream.fail = False
    assert await _read(engine, upstream, 0, 3) == [0, 1, 2]


async def test_symbols_do_not_share_coverage(engine):
    upstream = FakeUpstream()
    await _read(engine, upstream, 0, 3)
    await _read(engine, upstream, 0, 3, symbol="KRW-ETH")
    assert upstream.calls == [(0, 3), (0, 3)]


async def test_concurrent_reads_of_the_same_range_store_each_bar_once(engine):
    upstream = FakeUpstream(delay=0.2)
    results = await asyncio.gather(*(_read(engine, upstream, 0, 2_500) for _ in range(3)))
    assert all(r == list(range(2_500)) for r in results)
    assert await _sql("SELECT count(*), count(DISTINCT timestamp) FROM candles") == [(2_500, 2_500)]
