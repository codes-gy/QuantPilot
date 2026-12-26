"""paper 모드 코인 주문의 시뮬레이션 체결 어댑터.

Upbit에는 모의투자 서버가 없다. 그래서 TRADING_MODE=paper이면 broker.factory가 실제
UpbitBrokerAdapter 대신 이 어댑터를 돌려준다. 이 어댑터는 주문 API를 전혀 호출하지 않고,
시세 캐시(ingestor가 Upbit 공개 WebSocket으로 채우는 최신 체결가)로 즉시 체결된 것처럼
OrderResult를 만든다. 결과는 실제 주문과 같은 경로(OrderExecutionFacade)로 주문 기록·포지션·
일일 손익에 반영된다.

시뮬레이션 규칙 (실제 체결과 다를 수 있는 단순화):
- 시장가: 캐시 최신가로 전량 즉시 체결. 슬리피지는 반영하지 않는다.
- 지정가: 지금 가격으로 바로 체결될 수 있는 주문(매수: 지정가 >= 현재가, 매도: 지정가 <= 현재가)만
  현재가로 체결하고, 아니면 거부한다 — 미체결로 걸어 두는 주문은 시뮬레이션하지 않는다.
- 체결 단가는 실제 어댑터처럼 수수료를 반영한 실효 단가다 (PAPER_FEE_RATE).
- 최신가가 없으면(시세 캐시 TTL 30초 경과 등) 추측하지 않고 BrokerAPIError로 거부한다.
- 최소 주문 금액·원화 마켓 제한은 실제 어댑터와 똑같이 적용한다.
"""

import uuid
from datetime import datetime

from app.core.exceptions import BrokerAPIError, RiskLimitExceededError
from app.core.logging import get_logger
from app.features.broker.base import AssetClass, Balance, BrokerAdapter, OrderRequest, OrderResult, Quote
from app.features.broker.upbit.client import UpbitBrokerAdapter
from app.features.broker.upbit.limits import MIN_ORDER_KRW
from app.features.market_data.ports import PriceCachePort

logger = get_logger(__name__)

# Upbit 원화 마켓 일반 주문 수수료율(0.05%)을 가정한다. 이벤트·등급에 따라 실제 요율은 다를 수 있다.
PAPER_FEE_RATE = 0.0005


class UpbitPaperBrokerAdapter(BrokerAdapter):
    asset_class = AssetClass.CRYPTO

    def __init__(self, price_cache: PriceCachePort, quotes: UpbitBrokerAdapter | None = None) -> None:
        self._prices = price_cache
        # 현재가 조회(get_quote)는 인증이 필요 없는 공개 API라 paper 모드에서도 그대로 쓴다.
        # 주문 API는 live=False라 호출되면 NotImplementedError로 막힌다 (이 클래스는 호출하지 않는다).
        self._quotes = quotes

    async def place_order(self, order: OrderRequest) -> OrderResult:
        if not order.symbol.startswith("KRW-"):
            raise RiskLimitExceededError(f"원화 마켓(KRW-*)만 지원합니다: {order.symbol}")

        price = await self._prices.get_latest_price(AssetClass.CRYPTO, order.symbol)
        if price is None or price <= 0:
            raise BrokerAPIError(f"paper 체결 거부: {order.symbol}의 최근 시세가 없습니다 (ingestor 확인)")

        if order.order_type == "limit":
            if order.price is None:
                raise RiskLimitExceededError("지정가 주문에는 price가 필요합니다.")
            marketable = order.price >= price if order.side == "buy" else order.price <= price
            if not marketable:
                raise RiskLimitExceededError(
                    f"paper 모드는 바로 체결되지 않는 지정가 주문을 지원하지 않습니다: "
                    f"{order.side} {order.price} (현재가 {price})"
                )

        notional = order.quantity * price
        if notional < MIN_ORDER_KRW:
            raise RiskLimitExceededError(
                f"Upbit 최소 주문 금액({MIN_ORDER_KRW:,}원) 미만: 약 {notional:,.0f}원"
            )

        fee_factor = 1 + PAPER_FEE_RATE if order.side == "buy" else 1 - PAPER_FEE_RATE
        result = OrderResult(
            broker_order_id=f"paper-{uuid.uuid4()}",
            status="filled",
            filled_quantity=order.quantity,
            avg_fill_price=price * fee_factor,
            raw={"simulated": True, "market_price": price, "fee_rate": PAPER_FEE_RATE},
        )
        logger.info(
            "paper fill (simulated, no Upbit call): %s %s %s @ %s", order.symbol, order.side, order.quantity, price
        )
        return result

    async def cancel_order(self, broker_order_id: str) -> OrderResult:
        # 시뮬레이션 주문은 접수 즉시 체결되므로 취소할 미체결 주문이 없다.
        raise BrokerAPIError(f"paper 주문은 즉시 체결되어 취소할 수 없습니다: {broker_order_id}")

    async def get_balance(self) -> Balance:
        raise NotImplementedError("paper 모드 코인 잔고는 앱의 positions 테이블이 기준입니다.")

    async def get_order_fill_status(self, broker_order_id: str, ordered_at: datetime | None = None) -> OrderResult:
        # place_order가 항상 최종 상태(filled)를 돌려주므로 폴링 대상이 되지 않는다.
        raise BrokerAPIError(f"paper 주문은 체결 조회 대상이 아닙니다: {broker_order_id}")

    async def get_quote(self, symbol: str) -> Quote:
        if self._quotes is None:
            raise NotImplementedError
        return await self._quotes.get_quote(symbol)
