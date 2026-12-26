"""업비트 공개 캔들 API로 과거 시세를 가져오는 어댑터.

인증이 필요 없는 조회만 한다. 주문 어댑터(broker/upbit/client.py)와 일부러 분리해, 백테스트가
주문 기능을 가진 객체를 손에 쥐지 않게 한다.

`GET /v1/candles/...`는 `to` 이전(그 시각은 제외)에 시작한 봉을 최신순으로 한 번에 최대 200개 준다.
"""

import asyncio
from datetime import datetime

import httpx

from app.core.exceptions import HistoricalPriceError
from app.features.broker.base import AssetClass
from app.features.market_data.ports import Bar, CandleInterval, HistoricalPriceSource

UPBIT_BASE_URL = "https://api.upbit.com"
PAGE_SIZE = 200
# 업비트 시세 조회 제한(IP당 초당 10회)보다 느리게 부른다.
REQUEST_GAP_SECONDS = 0.15

_PATHS = {
    CandleInterval.M5: "/v1/candles/minutes/5",
    CandleInterval.H1: "/v1/candles/minutes/60",
    CandleInterval.D1: "/v1/candles/days",
}


class UpbitCandleSource(HistoricalPriceSource):
    def __init__(
        self, http: httpx.AsyncClient | None = None, request_gap_seconds: float = REQUEST_GAP_SECONDS
    ) -> None:
        self._http = http
        self._gap = request_gap_seconds

    async def get_candles(
        self, asset_class: AssetClass, symbol: str, interval: CandleInterval, start: datetime, end: datetime
    ) -> list[Bar]:
        if asset_class is not AssetClass.CRYPTO:
            raise HistoricalPriceError("업비트 과거 시세는 코인만 지원해요.")
        if self._http is not None:
            return await self._collect(self._http, symbol, interval, start, end)
        async with httpx.AsyncClient(base_url=UPBIT_BASE_URL, timeout=10.0) as http:
            return await self._collect(http, symbol, interval, start, end)

    async def _collect(
        self, http: httpx.AsyncClient, symbol: str, interval: CandleInterval, start: datetime, end: datetime
    ) -> list[Bar]:
        bars: list[Bar] = []
        cursor = end
        while cursor > start:
            page = await self._fetch_page(http, symbol, interval, cursor)
            bars.extend(bar for bar in page if start <= bar.timestamp < end)
            if len(page) < PAGE_SIZE:
                break  # 상장 이전까지 다 받았다
            oldest = min(bar.timestamp for bar in page)
            if oldest >= cursor:
                raise HistoricalPriceError("업비트 과거 시세 조회가 진행되지 않아 멈췄어요.")
            cursor = oldest
            if cursor > start:
                await asyncio.sleep(self._gap)
        return sorted(bars, key=lambda bar: bar.timestamp)

    async def _fetch_page(
        self, http: httpx.AsyncClient, symbol: str, interval: CandleInterval, to: datetime
    ) -> list[Bar]:
        params = {"market": symbol, "count": PAGE_SIZE, "to": f"{to.isoformat()}Z"}
        try:
            response = await http.get(_PATHS[interval], params=params)
        except httpx.HTTPError as exc:
            raise HistoricalPriceError("업비트에 연결하지 못했어요. 잠시 후 다시 시도해 주세요.") from exc
        if response.status_code == 404:
            raise HistoricalPriceError(f"업비트에 없는 마켓이에요: {symbol}")
        if response.status_code >= 400:
            raise HistoricalPriceError(f"업비트 과거 시세 조회에 실패했어요 (HTTP {response.status_code}).")
        try:
            return [
                Bar(
                    timestamp=datetime.fromisoformat(row["candle_date_time_utc"]),
                    open=float(row["opening_price"]),
                    high=float(row["high_price"]),
                    low=float(row["low_price"]),
                    close=float(row["trade_price"]),
                    volume=float(row["candle_acc_trade_volume"]),
                )
                for row in response.json()
            ]
        except (ValueError, KeyError, TypeError) as exc:
            raise HistoricalPriceError("업비트 과거 시세 응답을 해석하지 못했어요.") from exc
