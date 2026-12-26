"""업비트 공개 캔들 어댑터. 네트워크 없이 httpx.MockTransport로 페이지 나누기와 오류 처리를 확인한다."""

from datetime import datetime, timedelta

import httpx
import pytest

from app.core.exceptions import HistoricalPriceError
from app.features.broker.base import AssetClass
from app.features.market_data.ports import CandleInterval
from app.features.market_data.upbit_candles import UpbitCandleSource

START = datetime(2026, 1, 1)


def _row(ts: datetime, price: float = 100.0) -> dict:
    return {
        "market": "KRW-BTC", "candle_date_time_utc": ts.isoformat(),
        "opening_price": price, "high_price": price + 2, "low_price": price - 2, "trade_price": price + 1,
        "candle_acc_trade_volume": 3.5,
    }


class FakeUpbit:
    """실제 API처럼 `to` 이전 봉을 최신순으로 최대 count개 돌려준다."""

    def __init__(self, times: list[datetime]) -> None:
        self.times = times
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        to = datetime.fromisoformat(request.url.params["to"].removesuffix("Z"))
        count = int(request.url.params["count"])
        page = sorted((t for t in self.times if t < to), reverse=True)[:count]
        return httpx.Response(200, json=[_row(t) for t in page])


def _source(handler) -> UpbitCandleSource:
    http = httpx.AsyncClient(base_url="https://upbit.test", transport=httpx.MockTransport(handler))
    return UpbitCandleSource(http=http, request_gap_seconds=0)


async def _get(source: UpbitCandleSource, end: datetime, interval: CandleInterval = CandleInterval.H1):
    return await source.get_candles(AssetClass.CRYPTO, "KRW-BTC", interval, START, end)


async def test_pages_backwards_and_returns_ascending_bars_inside_the_range():
    hours = [START + timedelta(hours=h) for h in range(-10, 460)]
    upbit = FakeUpbit(hours)

    bars = await _get(_source(upbit), START + timedelta(hours=450))

    assert [b.timestamp for b in bars] == [START + timedelta(hours=h) for h in range(450)]
    assert (bars[0].open, bars[0].high, bars[0].low, bars[0].close, bars[0].volume) == (100, 102, 98, 101, 3.5)
    assert len(upbit.requests) == 3
    assert upbit.requests[0].url.path == "/v1/candles/minutes/60"
    assert "authorization" not in upbit.requests[0].headers


async def test_missing_hours_are_left_out_not_invented():
    """거래가 없던 시간은 업비트가 봉을 주지 않는다."""
    upbit = FakeUpbit([START, START + timedelta(hours=5)])
    bars = await _get(_source(upbit), START + timedelta(hours=10))
    assert [b.timestamp.hour for b in bars] == [0, 5]


async def test_period_before_listing_returns_nothing():
    assert await _get(_source(FakeUpbit([])), START + timedelta(days=1), CandleInterval.D1) == []


@pytest.mark.parametrize(
    "response, message",
    [
        (httpx.Response(404, json={"error": {"name": 404, "message": "Code not found"}}), "없는 마켓"),
        (httpx.Response(429, json={"error": {"name": "too_many_requests"}}), "429"),
        (httpx.Response(200, text="<html>"), "해석"),
        (httpx.Response(200, json=[{"market": "KRW-BTC"}]), "해석"),
    ],
)
async def test_bad_responses_become_historical_price_error(response, message):
    with pytest.raises(HistoricalPriceError, match=message):
        await _get(_source(lambda _: response), START + timedelta(hours=1))


async def test_network_failure_becomes_historical_price_error():
    def fail(request):
        raise httpx.ConnectError("down", request=request)

    with pytest.raises(HistoricalPriceError, match="연결"):
        await _get(_source(fail), START + timedelta(hours=1))


async def test_repeated_page_does_not_loop_forever():
    """서버가 `to`를 무시하고 같은 페이지를 계속 주면 멈춘다."""
    page = [_row(START + timedelta(hours=h)) for h in range(300, 100, -1)]
    with pytest.raises(HistoricalPriceError, match="진행"):
        await _get(_source(lambda _: httpx.Response(200, json=page)), START + timedelta(hours=400))


async def test_stock_is_not_supported():
    with pytest.raises(HistoricalPriceError, match="코인"):
        await _source(FakeUpbit([])).get_candles(
            AssetClass.KR_STOCK, "005930", CandleInterval.D1, START, START + timedelta(days=1)
        )
