"""백테스트용 가상 브로커와 메모리 저장소.

실거래와 같은 OrderExecutionFacade에 끼워 넣어 포지션 한도 확인, 평단가, 실현손익 계산을 그대로 쓴다.
네트워크, DB, Redis를 전혀 쓰지 않는다.
"""

from datetime import datetime

from app.core.exceptions import RiskLimitExceededError
from app.features.broker.base import AssetClass, Balance, BrokerAdapter, OrderRequest, OrderResult
from app.features.broker.upbit.limits import MIN_ORDER_KRW
from app.features.risk.ports import DailyPnlRepository, KillSwitchRepository
from app.features.trading.models import Order, Position
from app.features.trading.ports import OrderRepository, PositionRepository, TradingUnitOfWork


class SimulatedBroker(BrokerAdapter):
    """set_price로 받은 가격(다음 봉 시가)에 전량 체결한다. 슬리피지는 반영하지 않는다.

    체결 단가는 업비트 어댑터처럼 수수료를 반영한 실효 단가로 돌려준다.
    """

    asset_class = AssetClass.CRYPTO

    def __init__(self, cash: float, fee_rate: float) -> None:
        self.cash = cash
        self._fee_rate = fee_rate
        self._price: float | None = None

    def set_price(self, price: float) -> None:
        self._price = price

    async def place_order(self, order: OrderRequest) -> OrderResult:
        if self._price is None:
            raise RiskLimitExceededError("체결 가격이 정해지지 않았습니다.")
        notional = order.quantity * self._price
        if notional < MIN_ORDER_KRW:
            raise RiskLimitExceededError(f"최소 주문 금액({MIN_ORDER_KRW:,}원) 미만: 약 {notional:,.0f}원")

        fee = notional * self._fee_rate
        if order.side == "buy":
            if notional + fee > self.cash:
                raise RiskLimitExceededError("투자금이 부족합니다.")
            self.cash -= notional + fee
            effective = notional + fee
        else:
            self.cash += notional - fee
            effective = notional - fee
        return OrderResult(
            broker_order_id=f"simulated-{order.client_order_id}",
            status="filled",
            filled_quantity=order.quantity,
            avg_fill_price=effective / order.quantity,
        )

    async def cancel_order(self, broker_order_id: str) -> OrderResult:
        raise NotImplementedError("가상 주문은 바로 체결되어 취소할 것이 없습니다.")

    async def get_balance(self) -> Balance:
        return Balance(cash=self.cash, positions={})

    async def get_order_fill_status(self, broker_order_id: str, ordered_at: datetime | None = None) -> OrderResult:
        raise NotImplementedError("가상 주문은 바로 체결되어 다시 조회하지 않습니다.")


class InMemoryOrders(OrderRepository):
    """가상 주문은 제출하자마자 끝나므로 미체결 주문이 없고, 다시 찾을 일도 없다."""

    async def list_recent(self, limit: int = 50) -> list[Order]:
        return []

    async def get_by_client_order_id(self, client_order_id: str) -> Order | None:
        return None

    async def list_pending(self) -> list[Order]:
        return []

    async def open_buy_quantity(self, symbol: str) -> float:
        return 0.0

    async def open_sell_quantity(self, symbol: str) -> float:
        return 0.0

    async def record_fill_progress(
        self, order: Order, *, status: str, filled_quantity: float, avg_fill_price: float | None
    ) -> bool:
        raise NotImplementedError("가상 주문은 체결을 나눠 확인하지 않습니다.")

    async def add(self, order: Order) -> Order:
        return order

    async def update(self, order: Order) -> Order:
        return order

    async def stage(self, order: Order) -> Order:
        return order


class InMemoryPositions(PositionRepository):
    def __init__(self) -> None:
        self._positions: dict[str, Position] = {}

    async def get_by_symbol(self, symbol: str) -> Position | None:
        return self._positions.get(symbol)

    async def upsert(self, position: Position) -> Position:
        self._positions[position.symbol] = position
        return position

    async def list_all(self) -> list[Position]:
        return list(self._positions.values())

    async def has_confirmed_mismatch(self, symbol: str) -> bool:
        return False


class NoTransaction(TradingUnitOfWork):
    async def lock_symbol(self, symbol: str) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


class KillSwitchOff(KillSwitchRepository):
    """실제 비상 정지 상태와 상관없이 돌린다. 백테스트가 비상 정지를 켜거나 끄지도 않는다."""

    async def is_engaged(self) -> bool:
        return False

    async def engage(self) -> None:
        return None

    async def release(self) -> None:
        return None


class PnlLedger(DailyPnlRepository):
    """파사드가 계산한 실현손익을 받아 적는다. 날짜별로 나누지 않으므로 일일 손실 한도는 흉내 내지 않는다."""

    def __init__(self) -> None:
        self.last = 0.0
        self._total = 0.0

    async def record_realized_pnl(self, amount: float) -> float:
        self.last = amount
        self._total += amount
        return self._total

    async def get_today_realized_pnl(self) -> float:
        return self._total
