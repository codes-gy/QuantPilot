"""OrderExecutionFacade(uow=InMemoryUnitOfWork(), 신호 -> 리스크 재확인 -> 주문 -> 포지션 반영) 테스트.

이 파사드가 실제 돈이 오가는 유일한 진입점인데도 기존에 전혀 테스트되어
있지 않아서 새로 작성했다. 특히 멱등성(재시도 시 중복 주문 방지)과
kill switch가 브로커 호출 *전에* 반드시 걸러지는지를 중점적으로 검증한다.
"""

import pytest

from app.core.exceptions import (
    BrokerAPIError,
    BrokerOrderStateUnknownError,
    KillSwitchEngagedError,
    RiskLimitExceededError,
)
from app.features.broker.base import AssetClass, Balance, BrokerAdapter, OrderRequest, OrderResult
from app.features.risk.guard import RiskGuard
from app.features.trading.facade import OrderExecutionFacade
from app.features.trading.models import Order, OrderStatus, Position
from app.features.trading.ports import OrderRepository, PositionRepository, TradingUnitOfWork


class InMemoryOrderRepository(OrderRepository):
    def __init__(self) -> None:
        self._orders_by_client_id: dict[str, Order] = {}
        # DB에 커밋된 (status, filled_quantity) — 같은 행을 따로 읽은 객체들 사이의 경합을 흉내 낸다.
        self._committed: dict[str, tuple[str, float]] = {}
        self._next_id = 1

    async def list_recent(self, limit: int = 50) -> list[Order]:
        return list(self._orders_by_client_id.values())[:limit]

    async def get_by_client_order_id(self, client_order_id: str) -> Order | None:
        return self._orders_by_client_id.get(client_order_id)

    async def list_pending(self) -> list[Order]:
        non_final = {OrderStatus.PENDING, OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED}
        return [
            order
            for order in self._orders_by_client_id.values()
            if OrderStatus(order.status) in non_final and order.broker_order_id is not None
        ]

    async def open_buy_quantity(self, symbol: str) -> float:
        return self._open_quantity(symbol, "buy")

    async def open_sell_quantity(self, symbol: str) -> float:
        return self._open_quantity(symbol, "sell")

    def _open_quantity(self, symbol: str, side: str) -> float:
        non_final = {OrderStatus.PENDING, OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.UNKNOWN}
        return sum(
            order.quantity - (order.filled_quantity or 0.0)
            for order in self._orders_by_client_id.values()
            if order.symbol == symbol and order.side == side and OrderStatus(order.status) in non_final
        )

    async def record_fill_progress(
        self, order: Order, *, status: str, filled_quantity: float, avg_fill_price: float | None
    ) -> bool:
        committed = self._committed[order.client_order_id]
        claimed = committed == (str(order.status), order.filled_quantity or 0.0)
        if claimed:
            self._committed[order.client_order_id] = (str(status), filled_quantity)
            stored = self._orders_by_client_id[order.client_order_id]
            stored.status, stored.filled_quantity, stored.avg_fill_price = status, filled_quantity, avg_fill_price
        # refresh: 호출부의 객체를 커밋된 최신 값으로 맞춘다.
        order.status, order.filled_quantity = self._committed[order.client_order_id]
        if claimed:
            order.avg_fill_price = avg_fill_price
        return claimed

    async def add(self, order: Order) -> Order:
        order.id = self._next_id
        self._next_id += 1
        self._orders_by_client_id[order.client_order_id] = order
        self._committed[order.client_order_id] = (str(order.status), order.filled_quantity or 0.0)
        return order

    async def update(self, order: Order) -> Order:
        self._orders_by_client_id[order.client_order_id] = order
        self._committed[order.client_order_id] = (str(order.status), order.filled_quantity or 0.0)
        return order

    async def stage(self, order: Order) -> Order:
        return await self.update(order)


class InMemoryUnitOfWork(TradingUnitOfWork):
    """메모리 저장소는 쓰는 즉시 반영되므로 커밋/롤백 횟수만 센다."""

    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0
        self.locked: list[str] = []

    async def lock_symbol(self, symbol: str) -> None:
        self.locked.append(symbol)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


class InMemoryPositionRepository(PositionRepository):
    def __init__(self) -> None:
        self._positions_by_symbol: dict[str, Position] = {}
        self.mismatched: set[str] = set()

    async def has_confirmed_mismatch(self, symbol: str) -> bool:
        return symbol in self.mismatched

    async def get_by_symbol(self, symbol: str) -> Position | None:
        return self._positions_by_symbol.get(symbol)

    async def upsert(self, position: Position) -> Position:
        self._positions_by_symbol[position.symbol] = position
        return position

    async def list_all(self) -> list[Position]:
        return [p for p in self._positions_by_symbol.values() if p.quantity != 0]


class FakeBroker(BrokerAdapter):
    asset_class = AssetClass.KR_STOCK

    def __init__(self, result: OrderResult, fill_status_results: list[OrderResult] | None = None) -> None:
        self._result = result
        # poll_and_apply_fill이 호출될 때마다 순서대로 하나씩 반환한다 (여러 폴링 사이클 시뮬레이션용).
        self._fill_status_results = list(fill_status_results or [])
        self.calls: list[OrderRequest] = []
        self.fill_status_calls: list[str] = []

    async def place_order(self, order: OrderRequest) -> OrderResult:
        self.calls.append(order)
        if isinstance(self._result, Exception):
            raise self._result
        return self._result

    async def cancel_order(self, broker_order_id: str) -> OrderResult:
        raise NotImplementedError

    async def get_balance(self) -> Balance:
        raise NotImplementedError

    async def get_order_fill_status(self, broker_order_id: str, ordered_at=None) -> OrderResult:
        self.fill_status_calls.append(broker_order_id)
        if not self._fill_status_results:
            raise AssertionError("get_order_fill_status called more times than fill_status_results provided")
        return self._fill_status_results.pop(0)


@pytest.fixture
def orders() -> InMemoryOrderRepository:
    return InMemoryOrderRepository()


@pytest.fixture
def positions() -> InMemoryPositionRepository:
    return InMemoryPositionRepository()


async def test_submit_order_blocked_by_kill_switch_before_reaching_broker(orders, positions, kill_switch):
    await kill_switch.engage()
    guard = RiskGuard(kill_switch=kill_switch)
    broker = FakeBroker(OrderResult(broker_order_id="x", status="filled", filled_quantity=1, avg_fill_price=100))
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=broker)

    with pytest.raises(KillSwitchEngagedError):
        await facade.submit_order(symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock", quantity=1)

    assert broker.calls == []  # 킬스위치에 걸리면 브로커까지 절대 도달하면 안 된다


async def test_submit_order_places_order_and_creates_position_on_buy_fill(orders, positions, kill_switch):
    guard = RiskGuard(kill_switch=kill_switch)
    broker = FakeBroker(
        OrderResult(broker_order_id="broker-1", status="filled", filled_quantity=10, avg_fill_price=70_000)
    )
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=broker)

    order = await facade.submit_order(
        symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock", quantity=10, client_order_id="cid-1"
    )

    assert order.status == OrderStatus.FILLED
    assert len(broker.calls) == 1

    position = await positions.get_by_symbol("005930")
    assert position is not None
    assert position.quantity == 10
    assert position.avg_entry_price == 70_000


async def test_submit_order_is_idempotent_for_already_completed_orders(orders, positions, kill_switch):
    guard = RiskGuard(kill_switch=kill_switch)
    broker = FakeBroker(
        OrderResult(broker_order_id="broker-1", status="filled", filled_quantity=10, avg_fill_price=70_000)
    )
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=broker)

    first = await facade.submit_order(
        symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock", quantity=10, client_order_id="cid-dup"
    )
    second = await facade.submit_order(
        symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock", quantity=10, client_order_id="cid-dup"
    )

    assert first.id == second.id
    assert len(broker.calls) == 1  # Celery 재시도를 흉내낸 두 번째 호출은 브로커까지 가면 안 된다 (멱등성)


async def test_submit_order_averages_entry_price_across_multiple_buys(orders, positions, kill_switch):
    guard = RiskGuard(kill_switch=kill_switch)

    broker1 = FakeBroker(OrderResult(broker_order_id="b1", status="filled", filled_quantity=10, avg_fill_price=70_000))
    facade1 = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=broker1)
    await facade1.submit_order(symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock", quantity=10, client_order_id="cid-buy-1")

    broker2 = FakeBroker(OrderResult(broker_order_id="b2", status="filled", filled_quantity=10, avg_fill_price=90_000))
    facade2 = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=broker2)
    await facade2.submit_order(symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock", quantity=10, client_order_id="cid-buy-2")

    position = await positions.get_by_symbol("005930")
    assert position.quantity == 20
    assert position.avg_entry_price == 80_000  # (70,000*10 + 90,000*10) / 20


async def test_submit_order_records_realized_pnl_on_sell_fill(orders, positions, kill_switch, daily_pnl):
    guard = RiskGuard(kill_switch=kill_switch, daily_pnl=daily_pnl, daily_loss_limit_krw=None)

    buy_broker = FakeBroker(OrderResult(broker_order_id="b1", status="filled", filled_quantity=10, avg_fill_price=70_000))
    buy_facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=buy_broker)
    await buy_facade.submit_order(symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock", quantity=10, client_order_id="cid-buy")

    sell_broker = FakeBroker(OrderResult(broker_order_id="b2", status="filled", filled_quantity=10, avg_fill_price=75_000))
    sell_facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=sell_broker)
    await sell_facade.submit_order(symbol="005930", side="sell", asset_class="kr_stock", quantity=10, client_order_id="cid-sell")

    assert await daily_pnl.get_today_realized_pnl() == 50_000  # (75,000 - 70,000) * 10
    position = await positions.get_by_symbol("005930")
    assert position.quantity == 0
    assert position.avg_entry_price == 70_000  # 매도는 남은 수량 기준 평단가를 바꾸지 않는다


async def test_submit_order_engages_kill_switch_when_sell_fill_breaches_daily_loss_limit(
    orders, positions, kill_switch, daily_pnl
):
    guard = RiskGuard(kill_switch=kill_switch, daily_pnl=daily_pnl, daily_loss_limit_krw=100_000)

    buy_broker = FakeBroker(OrderResult(broker_order_id="b1", status="filled", filled_quantity=10, avg_fill_price=70_000))
    buy_facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=buy_broker)
    await buy_facade.submit_order(symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock", quantity=10, client_order_id="cid-buy")

    # 200,000원 손실로 매도 체결 -> 일일 한도(100,000원) 초과 -> kill switch 자동 발동
    sell_broker = FakeBroker(OrderResult(broker_order_id="b2", status="filled", filled_quantity=10, avg_fill_price=50_000))
    sell_facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=sell_broker)
    await sell_facade.submit_order(symbol="005930", side="sell", asset_class="kr_stock", quantity=10, client_order_id="cid-sell")

    assert await kill_switch.is_engaged() is True

    # 다음 주문부터는 즉시 차단되어야 한다
    with pytest.raises(KillSwitchEngagedError):
        await sell_facade.submit_order(symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock", quantity=1, client_order_id="cid-next")


# --- 체결 확인 폴링 (KIS처럼 place_order 응답이 접수 확인뿐인 브로커용) ---


async def test_submit_order_with_accepted_only_response_does_not_update_position_yet(orders, positions, kill_switch):
    """KIS order-cash처럼 접수만 확인해주는 브로커는, submit_order() 시점에는 포지션을
    갱신하면 안 된다 (아직 체결 여부를 모르기 때문) — 이후 폴링이 담당해야 한다.
    """
    guard = RiskGuard(kill_switch=kill_switch)
    broker = FakeBroker(OrderResult(broker_order_id="b1", status="accepted"))
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=broker)

    order = await facade.submit_order(
        symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock", quantity=10, client_order_id="cid-accept"
    )

    assert order.status == OrderStatus.ACCEPTED
    assert await positions.get_by_symbol("005930") is None  # 아직 체결 확인 전이라 포지션 없음


async def test_pending_order_appears_in_list_pending_until_filled(orders, positions, kill_switch):
    guard = RiskGuard(kill_switch=kill_switch)
    broker = FakeBroker(OrderResult(broker_order_id="b1", status="accepted"))
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=broker)

    order = await facade.submit_order(
        symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock", quantity=10, client_order_id="cid-pending"
    )

    pending = await orders.list_pending()
    assert [o.client_order_id for o in pending] == [order.client_order_id]


async def test_poll_and_apply_fill_updates_position_when_broker_reports_full_fill(orders, positions, kill_switch):
    guard = RiskGuard(kill_switch=kill_switch)
    submit_broker = FakeBroker(OrderResult(broker_order_id="b1", status="accepted"))
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=submit_broker)
    order = await facade.submit_order(
        symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock", quantity=10, client_order_id="cid-poll"
    )
    assert await positions.get_by_symbol("005930") is None

    # 다음 폴링 사이클: 이번엔 전량 체결로 확인됨
    poll_broker = FakeBroker(
        OrderResult(broker_order_id="b1", status="accepted"),  # 사용 안 함
        fill_status_results=[
            OrderResult(broker_order_id="b1", status="filled", filled_quantity=10, avg_fill_price=70_000)
        ],
    )
    poll_facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=poll_broker)
    updated = await poll_facade.poll_and_apply_fill(order)

    assert updated.status == OrderStatus.FILLED
    assert updated.filled_quantity == 10
    position = await positions.get_by_symbol("005930")
    assert position is not None
    assert position.quantity == 10
    assert position.avg_entry_price == 70_000

    # 체결이 끝났으니 더 이상 폴링 대상이 아니어야 한다
    assert await orders.list_pending() == []


async def test_poll_and_apply_fill_does_not_double_count_across_multiple_partial_fills(orders, positions, kill_switch):
    """같은 주문을 두 번의 폴링 사이클에 걸쳐 확인할 때(부분체결 -> 완전체결), 포지션에
    각 사이클의 '신규 체결분'만 반영되어야 한다 (누적치를 두 번 더하면 안 된다).
    """
    guard = RiskGuard(kill_switch=kill_switch)
    submit_broker = FakeBroker(OrderResult(broker_order_id="b1", status="accepted"))
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=submit_broker)
    order = await facade.submit_order(
        symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock", quantity=10, client_order_id="cid-partial"
    )

    # 1차 폴링: 10주 중 4주만 부분체결
    poll_broker = FakeBroker(
        OrderResult(broker_order_id="b1", status="accepted"),
        fill_status_results=[
            OrderResult(broker_order_id="b1", status="partially_filled", filled_quantity=4, avg_fill_price=70_000),
        ],
    )
    poll_facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=poll_broker)
    order = await poll_facade.poll_and_apply_fill(order)

    assert order.status == OrderStatus.PARTIALLY_FILLED
    assert (await positions.get_by_symbol("005930")).quantity == 4

    # 2차 폴링: 누적 10주 전량 체결 (신규 체결분은 6주)
    poll_broker_2 = FakeBroker(
        OrderResult(broker_order_id="b1", status="accepted"),
        fill_status_results=[
            OrderResult(broker_order_id="b1", status="filled", filled_quantity=10, avg_fill_price=70_000),
        ],
    )
    poll_facade_2 = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=poll_broker_2)
    order = await poll_facade_2.poll_and_apply_fill(order)

    assert order.status == OrderStatus.FILLED
    position = await positions.get_by_symbol("005930")
    assert position.quantity == 10  # 4 + 6, 4 + 10이 아님 (중복 반영 안 됨)


async def test_poll_and_apply_fill_is_noop_when_broker_reports_no_change(orders, positions, kill_switch):
    guard = RiskGuard(kill_switch=kill_switch)
    submit_broker = FakeBroker(OrderResult(broker_order_id="b1", status="accepted"))
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=submit_broker)
    order = await facade.submit_order(
        symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock", quantity=10, client_order_id="cid-nochange"
    )

    poll_broker = FakeBroker(
        OrderResult(broker_order_id="b1", status="accepted"),
        fill_status_results=[OrderResult(broker_order_id="b1", status="accepted")],  # 아직 그대로 미체결
    )
    poll_facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=poll_broker)
    updated = await poll_facade.poll_and_apply_fill(order)

    assert updated.status == OrderStatus.ACCEPTED
    assert await positions.get_by_symbol("005930") is None


async def test_poll_and_apply_fill_engages_kill_switch_when_late_confirmed_sell_breaches_daily_limit(
    orders, positions, kill_switch, daily_pnl
):
    """매도 주문이 즉시 체결 응답 없이 접수만 됐다가, 나중에 폴링으로 체결이 확인되는
    경우에도 일일 손실 한도 서킷브레이커가 정상적으로 발동해야 한다.
    """
    guard = RiskGuard(kill_switch=kill_switch, daily_pnl=daily_pnl, daily_loss_limit_krw=100_000)

    # 매수로 포지션을 미리 만들어둔다 (즉시 체결)
    buy_broker = FakeBroker(OrderResult(broker_order_id="b1", status="filled", filled_quantity=10, avg_fill_price=70_000))
    buy_facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=buy_broker)
    await buy_facade.submit_order(symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock", quantity=10, client_order_id="cid-buy")

    # 매도 주문은 접수만 확인됨
    sell_submit_broker = FakeBroker(OrderResult(broker_order_id="b2", status="accepted"))
    sell_facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=sell_submit_broker)
    sell_order = await sell_facade.submit_order(
        symbol="005930", side="sell", asset_class="kr_stock", quantity=10, client_order_id="cid-sell"
    )
    assert await kill_switch.is_engaged() is False  # 아직 체결 확인 전

    # 폴링으로 200,000원 손실 체결이 뒤늦게 확인됨 -> 한도 초과 -> kill switch 발동
    poll_broker = FakeBroker(
        OrderResult(broker_order_id="b2", status="accepted"),
        fill_status_results=[
            OrderResult(broker_order_id="b2", status="filled", filled_quantity=10, avg_fill_price=50_000)
        ],
    )
    poll_facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=poll_broker)
    await poll_facade.poll_and_apply_fill(sell_order)

    assert await kill_switch.is_engaged() is True


# --- 주문 직전 포지션 한도 재확인 ---


async def test_buy_without_position_limit_is_refused_before_broker(orders, positions, kill_switch):
    """한도를 모르는 매수는 내보내지 않는다 (전략을 못 찾은 경우 등 — 실패 시 안전한 쪽)."""
    guard = RiskGuard(kill_switch=kill_switch)
    broker = FakeBroker(OrderResult(broker_order_id="b1", status="filled", filled_quantity=1, avg_fill_price=100))
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=broker)

    with pytest.raises(RiskLimitExceededError):
        await facade.submit_order(symbol="005930", side="buy", asset_class="kr_stock", quantity=1)

    assert broker.calls == []
    assert await orders.list_recent() == []


async def test_buy_refused_when_existing_position_plus_request_exceeds_limit(orders, positions, kill_switch):
    guard = RiskGuard(kill_switch=kill_switch)
    await positions.upsert(Position(asset_class="kr_stock", symbol="005930", quantity=10, avg_entry_price=70_000))
    broker = FakeBroker(OrderResult(broker_order_id="b1", status="filled", filled_quantity=1, avg_fill_price=70_000))
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=broker)

    with pytest.raises(RiskLimitExceededError):
        await facade.submit_order(
            symbol="005930", side="buy", asset_class="kr_stock", quantity=1, max_position_size=10
        )

    assert broker.calls == []


async def test_buy_refused_when_open_buy_orders_plus_request_exceed_limit(orders, positions, kill_switch):
    """접수만 되고 아직 체결 전인 매수(포지션에 안 잡힘)도 한도 계산에 넣어야 한다."""
    guard = RiskGuard(kill_switch=kill_switch)
    accepted_broker = FakeBroker(OrderResult(broker_order_id="b1", status="accepted"))
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=accepted_broker)
    await facade.submit_order(
        symbol="005930", side="buy", asset_class="kr_stock", quantity=10, max_position_size=10,
        client_order_id="cid-open",
    )

    with pytest.raises(RiskLimitExceededError):
        await facade.submit_order(
            symbol="005930", side="buy", asset_class="kr_stock", quantity=10, max_position_size=10,
            client_order_id="cid-second",
        )

    assert len(accepted_broker.calls) == 1


async def test_buy_within_limit_counts_existing_position(orders, positions, kill_switch):
    guard = RiskGuard(kill_switch=kill_switch)
    await positions.upsert(Position(asset_class="kr_stock", symbol="005930", quantity=4, avg_entry_price=70_000))
    broker = FakeBroker(OrderResult(broker_order_id="b1", status="filled", filled_quantity=6, avg_fill_price=70_000))
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=broker)

    order = await facade.submit_order(
        symbol="005930", side="buy", asset_class="kr_stock", quantity=6, max_position_size=10
    )

    assert order.status == OrderStatus.FILLED
    assert (await positions.get_by_symbol("005930")).quantity == 10


async def test_sell_more_than_held_is_refused_before_broker(orders, positions, kill_switch):
    guard = RiskGuard(kill_switch=kill_switch)
    await positions.upsert(Position(asset_class="kr_stock", symbol="005930", quantity=3, avg_entry_price=70_000))
    broker = FakeBroker(OrderResult(broker_order_id="b1", status="filled", filled_quantity=5, avg_fill_price=70_000))
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=broker)

    with pytest.raises(RiskLimitExceededError):
        await facade.submit_order(symbol="005930", side="sell", asset_class="kr_stock", quantity=5)

    assert broker.calls == []


async def test_sell_without_position_is_refused_before_broker(orders, positions, kill_switch):
    guard = RiskGuard(kill_switch=kill_switch)
    broker = FakeBroker(OrderResult(broker_order_id="b1", status="filled", filled_quantity=1, avg_fill_price=70_000))
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=broker)

    with pytest.raises(RiskLimitExceededError):
        await facade.submit_order(symbol="005930", side="sell", asset_class="kr_stock", quantity=1)

    assert broker.calls == []


# --- 브로커 호출 결과를 알 수 없을 때 (H4) ---


async def _submit_buy(facade, cid="cid-x"):
    return await facade.submit_order(
        symbol="005930", side="buy", asset_class="kr_stock", quantity=1, max_position_size=10, client_order_id=cid
    )


@pytest.mark.parametrize(
    "error",
    [BrokerOrderStateUnknownError("read timeout"), RuntimeError("unexpected adapter bug")],
)
async def test_unknown_broker_outcome_marks_order_unknown_and_is_never_resent(orders, positions, kill_switch, error):
    guard = RiskGuard(kill_switch=kill_switch)
    broker = FakeBroker(error)
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=broker)

    with pytest.raises(BrokerOrderStateUnknownError):
        await _submit_buy(facade, "cid-unknown")

    order = await orders.get_by_client_order_id("cid-unknown")
    assert order.status == OrderStatus.UNKNOWN
    assert order.broker_order_id is None

    # Celery 재시도나 같은 키로 다시 들어와도 브로커로 다시 보내지 않는다
    again = await _submit_buy(facade, "cid-unknown")
    assert again.status == OrderStatus.UNKNOWN
    assert len(broker.calls) == 1


async def test_definite_broker_failure_marks_order_rejected(orders, positions, kill_switch):
    guard = RiskGuard(kill_switch=kill_switch)
    broker = FakeBroker(BrokerAPIError("connect error"))
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=broker)

    with pytest.raises(BrokerAPIError):
        await _submit_buy(facade, "cid-rejected")

    assert (await orders.get_by_client_order_id("cid-rejected")).status == OrderStatus.REJECTED


async def test_adapter_refusing_before_send_marks_order_rejected(orders, positions, kill_switch):
    """Upbit 어댑터는 paper 모드에서 전송 전에 NotImplementedError를 던진다 — 보내지 않은 게
    확실하므로 UNKNOWN(종목 차단)이 아니라 REJECTED로 남아야 한다."""
    guard = RiskGuard(kill_switch=kill_switch)
    broker = FakeBroker(NotImplementedError("Upbit has no paper server"))
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=broker)

    with pytest.raises(NotImplementedError):
        await _submit_buy(facade, "cid-upbit-paper")

    assert (await orders.get_by_client_order_id("cid-upbit-paper")).status == OrderStatus.REJECTED


async def test_existing_pending_order_is_not_resent(orders, positions, kill_switch):
    """PENDING인데 결과가 없는 주문은 이전 시도가 브로커 호출 도중 죽은 것일 수 있다 — 재전송 금지."""
    guard = RiskGuard(kill_switch=kill_switch)
    await orders.add(
        Order(
            client_order_id="cid-crashed", asset_class="kr_stock", symbol="005930", side="buy",
            order_type="market", quantity=1, status=OrderStatus.PENDING, filled_quantity=0.0, trading_mode="paper",
        )
    )
    broker = FakeBroker(OrderResult(broker_order_id="b1", status="accepted"))
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=broker)

    order = await _submit_buy(facade, "cid-crashed")

    assert order.status == OrderStatus.PENDING
    assert broker.calls == []


async def test_unknown_order_counts_toward_position_limit(orders, positions, kill_switch):
    guard = RiskGuard(kill_switch=kill_switch)
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), 
        orders=orders, positions=positions, risk_guard=guard, broker=FakeBroker(BrokerOrderStateUnknownError("t"))
    )
    with pytest.raises(BrokerOrderStateUnknownError):
        await facade.submit_order(
            symbol="005930", side="buy", asset_class="kr_stock", quantity=10, max_position_size=10,
            client_order_id="cid-u",
        )

    ok_broker = FakeBroker(OrderResult(broker_order_id="b2", status="accepted"))
    facade2 = OrderExecutionFacade(uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, broker=ok_broker)
    with pytest.raises(RiskLimitExceededError):
        await facade2.submit_order(
            symbol="005930", side="buy", asset_class="kr_stock", quantity=1, max_position_size=10,
            client_order_id="cid-next",
        )
    assert ok_broker.calls == []


def _detached_copy(order: Order) -> Order:
    """다른 워커 프로세스가 같은 주문 행을 따로 읽어 온 상황을 흉내 낸다 (같은 행, 다른 객체)."""
    return Order(
        id=order.id,
        client_order_id=order.client_order_id,
        broker_order_id=order.broker_order_id,
        strategy_id=order.strategy_id,
        asset_class=order.asset_class,
        symbol=order.symbol,
        side=order.side,
        order_type=order.order_type,
        quantity=order.quantity,
        price=order.price,
        status=order.status,
        filled_quantity=order.filled_quantity,
        avg_fill_price=order.avg_fill_price,
        trading_mode=order.trading_mode,
    )


async def test_overlapping_polls_apply_the_same_fill_only_once(orders, positions, kill_switch):
    """M3: 폴링 두 개가 같은 주문의 이전 filled_quantity(0)를 읽은 뒤 둘 다 10주 체결을 확인해도,
    포지션에는 10주만 반영돼야 한다 (먼저 갱신한 쪽만 반영, 나머지는 건너뜀)."""
    guard = RiskGuard(kill_switch=kill_switch)
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), 
        orders=orders, positions=positions, risk_guard=guard,
        broker=FakeBroker(OrderResult(broker_order_id="b1", status="accepted")),
    )
    order = await facade.submit_order(
        symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock", quantity=10,
        client_order_id="cid-race",
    )
    seen_by_task_a = _detached_copy(order)
    seen_by_task_b = _detached_copy(order)

    def poller() -> OrderExecutionFacade:
        return OrderExecutionFacade(uow=InMemoryUnitOfWork(), 
            orders=orders, positions=positions, risk_guard=guard,
            broker=FakeBroker(
                OrderResult(broker_order_id="b1", status="accepted"),
                fill_status_results=[
                    OrderResult(broker_order_id="b1", status="filled", filled_quantity=10, avg_fill_price=70_000)
                ],
            ),
        )

    await poller().poll_and_apply_fill(seen_by_task_a)
    await poller().poll_and_apply_fill(seen_by_task_b)

    position = await positions.get_by_symbol("005930")
    assert position.quantity == 10  # 수정 전: 20 (같은 체결을 두 번 반영)


async def test_fill_rejection_and_unknown_are_notified(orders, positions, kill_switch, notifier):
    """기획: 체결·거부·접수 불명 주문이 앱 알림으로 나가야 한다 (전송 경로는 Redis Pub/Sub)."""
    guard = RiskGuard(kill_switch=kill_switch)

    def facade(result) -> OrderExecutionFacade:
        return OrderExecutionFacade(uow=InMemoryUnitOfWork(), 
            orders=orders, positions=positions, risk_guard=guard, broker=FakeBroker(result), notifier=notifier
        )

    await facade(OrderResult(broker_order_id="b1", status="filled", filled_quantity=2, avg_fill_price=70_000)).submit_order(
        symbol="005930", side="buy", max_position_size=10, asset_class="kr_stock", quantity=2, client_order_id="n1"
    )
    with pytest.raises(BrokerAPIError):
        await facade(BrokerAPIError("rejected")).submit_order(
            symbol="000660", side="buy", max_position_size=10, asset_class="kr_stock", quantity=1, client_order_id="n2"
        )
    with pytest.raises(BrokerOrderStateUnknownError):
        await facade(BrokerOrderStateUnknownError("timeout")).submit_order(
            symbol="035420", side="buy", max_position_size=10, asset_class="kr_stock", quantity=1, client_order_id="n3"
        )

    assert [event for event, _ in notifier.events] == ["order_filled", "order_rejected", "order_unknown"]
    assert "005930" in notifier.events[0][1]


async def test_notification_failure_does_not_break_order_processing(orders, positions, kill_switch):
    class BrokenNotifier:
        async def notify(self, event_type: str, message: str) -> None:
            raise ConnectionError("redis down")

    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), 
        orders=orders, positions=positions, risk_guard=RiskGuard(kill_switch=kill_switch),
        broker=FakeBroker(OrderResult(broker_order_id="b1", status="filled", filled_quantity=1, avg_fill_price=1)),
        notifier=BrokenNotifier(),
    )
    order = await facade.submit_order(
        symbol="005930", side="buy", max_position_size=10, asset_class="kr_stock", quantity=1, client_order_id="n4"
    )
    assert order.status == OrderStatus.FILLED
    assert (await positions.get_by_symbol("005930")).quantity == 1


async def test_later_partial_fill_is_settled_at_its_own_price_not_the_cumulative_average(orders, positions, kill_switch):
    """브로커는 누적 평균 체결가를 준다. 신규 체결분은 누적 평균이 아니라 그 구간의 실제 단가로 반영해야 한다.

    4주 @70,000 체결 후 누적 10주 평균 71,200이면 신규 6주의 단가는 (712,000-280,000)/6 = 72,000원.
    수정 전: 6주를 71,200원으로 반영해 평단가가 70,720원이 됐다 (실제 71,200원).
    """
    guard = RiskGuard(kill_switch=kill_switch)
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), 
        orders=orders, positions=positions, risk_guard=guard,
        broker=FakeBroker(OrderResult(broker_order_id="b1", status="accepted")),
    )
    order = await facade.submit_order(
        symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock", quantity=10, client_order_id="cid-avg"
    )
    poll = OrderExecutionFacade(uow=InMemoryUnitOfWork(), 
        orders=orders, positions=positions, risk_guard=guard,
        broker=FakeBroker(
            OrderResult(broker_order_id="b1", status="accepted"),
            fill_status_results=[
                OrderResult(broker_order_id="b1", status="partially_filled", filled_quantity=4, avg_fill_price=70_000),
                OrderResult(broker_order_id="b1", status="filled", filled_quantity=10, avg_fill_price=71_200),
            ],
        ),
    )
    order = await poll.poll_and_apply_fill(order)
    order = await poll.poll_and_apply_fill(order)

    position = await positions.get_by_symbol("005930")
    assert position.quantity == 10
    assert position.avg_entry_price == pytest.approx(71_200)


async def test_later_partial_sell_fill_records_pnl_at_its_own_price(orders, positions, kill_switch, daily_pnl):
    """매도 부분체결도 같은 규칙: 4주 @71,000 후 누적 10주 평균 71,600 -> 신규 6주 @72,000.
    실현손익 = 4*1,000 + 6*2,000 = 16,000원 (수정 전 13,600원)."""
    await positions.upsert(
        Position(trading_mode="paper", asset_class="kr_stock", symbol="005930", quantity=10, avg_entry_price=70_000)
    )
    guard = RiskGuard(kill_switch=kill_switch, daily_pnl=daily_pnl, daily_loss_limit_krw=1_000_000)
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), 
        orders=orders, positions=positions, risk_guard=guard,
        broker=FakeBroker(OrderResult(broker_order_id="s1", status="accepted")),
    )
    order = await facade.submit_order(
        symbol="005930", side="sell", asset_class="kr_stock", quantity=10, client_order_id="cid-sell-avg"
    )
    poll = OrderExecutionFacade(uow=InMemoryUnitOfWork(), 
        orders=orders, positions=positions, risk_guard=guard,
        broker=FakeBroker(
            OrderResult(broker_order_id="s1", status="accepted"),
            fill_status_results=[
                OrderResult(broker_order_id="s1", status="partially_filled", filled_quantity=4, avg_fill_price=71_000),
                OrderResult(broker_order_id="s1", status="filled", filled_quantity=10, avg_fill_price=71_600),
            ],
        ),
    )
    order = await poll.poll_and_apply_fill(order)
    order = await poll.poll_and_apply_fill(order)

    assert await daily_pnl.get_today_realized_pnl() == pytest.approx(16_000)


async def test_fill_is_committed_once_and_rolled_back_without_side_effects_when_position_write_fails(
    orders, kill_switch, daily_pnl, notifier
):
    """체결 반영은 커밋 한 번으로 확정한다. 포지션 쓰기가 실패하면 롤백하고, 손익 기록·체결 알림은 하지 않는다."""

    class FailingPositions(InMemoryPositionRepository):
        async def upsert(self, position: Position) -> Position:
            raise RuntimeError("db connection lost")

    await orders.add(
        Order(client_order_id="cid-uow", asset_class="kr_stock", symbol="005930", side="sell", order_type="market",
              quantity=10, status=OrderStatus.ACCEPTED, filled_quantity=0.0, trading_mode="paper", broker_order_id="b1")
    )
    positions = FailingPositions()
    positions._positions_by_symbol["005930"] = Position(
        trading_mode="paper", asset_class="kr_stock", symbol="005930", quantity=10, avg_entry_price=70_000
    )
    uow = InMemoryUnitOfWork()
    facade = OrderExecutionFacade(
        uow=uow, orders=orders, positions=positions,
        risk_guard=RiskGuard(kill_switch=kill_switch, daily_pnl=daily_pnl, daily_loss_limit_krw=1_000_000),
        broker=FakeBroker(OrderResult(broker_order_id="b1", status="accepted"),
                          fill_status_results=[OrderResult(broker_order_id="b1", status="filled",
                                                           filled_quantity=10, avg_fill_price=60_000)]),
        notifier=notifier,
    )
    order = await orders.get_by_client_order_id("cid-uow")
    with pytest.raises(RuntimeError):
        await facade.poll_and_apply_fill(order)

    assert (uow.commits, uow.rollbacks) == (0, 1)
    assert await daily_pnl.get_today_realized_pnl() == 0
    assert not [e for e in notifier.events if e[0] == "order_filled"]


class RecordingMetrics:
    def __init__(self) -> None:
        self.counters: list[tuple[str, dict]] = []
        self.observed: list[tuple[str, float, dict]] = []

    async def incr(self, name: str, amount: float = 1, **labels: str) -> None:
        self.counters.append((name, labels))

    async def observe(self, name: str, value: float, **labels: str) -> None:
        self.observed.append((name, value, labels))


async def test_order_outcomes_and_fills_are_counted(orders, positions, kill_switch):
    metrics = RecordingMetrics()
    guard = RiskGuard(kill_switch=kill_switch)
    filled = OrderExecutionFacade(
        uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, metrics=metrics,
        broker=FakeBroker(OrderResult(broker_order_id="b1", status="filled", filled_quantity=10, avg_fill_price=70_000)),
    )
    await filled.submit_order(symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock",
                              quantity=10, client_order_id="cid-m1")
    rejected = OrderExecutionFacade(
        uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=guard, metrics=metrics,
        broker=FakeBroker(BrokerAPIError("rt_cd=1")),
    )
    with pytest.raises(BrokerAPIError):
        await rejected.submit_order(symbol="000660", side="buy", max_position_size=1_000, asset_class="kr_stock",
                                    quantity=1, client_order_id="cid-m2")

    assert ("orders_total", {"mode": "paper", "side": "buy", "outcome": "filled"}) in metrics.counters
    assert ("orders_total", {"mode": "paper", "side": "buy", "outcome": "rejected"}) in metrics.counters
    assert ("order_fills_total", {"mode": "paper", "side": "buy"}) in metrics.counters
    assert [name for name, _, _ in metrics.observed] == ["order_broker_seconds", "order_broker_seconds"]


async def test_order_events_are_logged_with_structured_fields(orders, positions, kill_switch, caplog):
    caplog.set_level("INFO", logger="app.features.trading.facade")
    facade = OrderExecutionFacade(
        uow=InMemoryUnitOfWork(), orders=orders, positions=positions, risk_guard=RiskGuard(kill_switch=kill_switch),
        broker=FakeBroker(OrderResult(broker_order_id="b1", status="accepted")),
    )
    await facade.submit_order(symbol="005930", side="buy", max_position_size=1_000, asset_class="kr_stock",
                              quantity=10, client_order_id="cid-log")
    events = [r for r in caplog.records if getattr(r, "event", None) == "order_submitted"]
    assert len(events) == 1
    assert (events[0].client_order_id, events[0].symbol, events[0].status, events[0].trading_mode) == (
        "cid-log", "005930", "accepted", "paper"
    )


# --- 누적 체결 수량이 줄어든 조회 결과 ---


async def _order_partially_filled(orders, positions, kill_switch, polls, notifier=None):
    """10주 매수 중 4주(@70,000)가 이미 반영된 주문과, 이어질 조회 결과를 내는 파사드."""
    facade = OrderExecutionFacade(
        uow=InMemoryUnitOfWork(), orders=orders, positions=positions, notifier=notifier,
        risk_guard=RiskGuard(kill_switch=kill_switch),
        broker=FakeBroker(
            OrderResult(broker_order_id="b1", status="accepted"),
            fill_status_results=[
                OrderResult(broker_order_id="b1", status="partially_filled", filled_quantity=4, avg_fill_price=70_000),
                *polls,
            ],
        ),
    )
    order = await facade.submit_order(
        symbol="005930", side="buy", max_position_size=10, asset_class="kr_stock", quantity=10, client_order_id="cid-dec"
    )
    return facade, await facade.poll_and_apply_fill(order)


async def test_decreased_fill_quantity_is_ignored_and_later_fill_is_counted_once(
    orders, positions, kill_switch, caplog
):
    """4주 반영 뒤 0주로 조회됐다가 10주가 오면 6주만 더해야 한다 (수정 전: 4 + 10 = 14주)."""
    facade, order = await _order_partially_filled(orders, positions, kill_switch, [
        OrderResult(broker_order_id="b1", status="accepted", filled_quantity=0),
        OrderResult(broker_order_id="b1", status="filled", filled_quantity=10, avg_fill_price=71_200),
    ])

    order = await facade.poll_and_apply_fill(order)
    assert (order.status, order.filled_quantity, order.avg_fill_price) == ("partially_filled", 4, 70_000)
    assert [r for r in caplog.records if r.levelname == "WARNING" and "cid-dec" in r.getMessage()]

    order = await facade.poll_and_apply_fill(order)
    assert (order.status, order.filled_quantity) == (OrderStatus.FILLED, 10)
    position = await positions.get_by_symbol("005930")
    assert position.quantity == 10
    assert position.avg_entry_price == pytest.approx(71_200)


@pytest.mark.parametrize("status", ["filled", "cancelled", "rejected", "unknown"])
async def test_decreased_fill_with_final_status_is_left_for_a_human(
    orders, positions, kill_switch, notifier, status
):
    """끝났다는 응답의 체결 수량이 이미 반영한 수량보다 적으면 어느 쪽이 맞는지 알 수 없다.
    기존 수량과 단가를 지키고 unknown으로 남겨 사람이 확인하게 한다."""
    facade, order = await _order_partially_filled(orders, positions, kill_switch, [
        OrderResult(broker_order_id="b1", status=status, filled_quantity=0),
    ], notifier)

    order = await facade.poll_and_apply_fill(order)

    assert (order.status, order.filled_quantity, order.avg_fill_price) == (OrderStatus.UNKNOWN, 4, 70_000)
    assert (await positions.get_by_symbol("005930")).quantity == 4
    assert notifier.events[-1][0] == "order_unknown"
    assert await orders.list_pending() == []


async def test_cancelled_with_the_same_fill_quantity_still_closes_normally(orders, positions, kill_switch):
    facade, order = await _order_partially_filled(orders, positions, kill_switch, [
        OrderResult(broker_order_id="b1", status="cancelled", filled_quantity=4, avg_fill_price=70_000),
    ])
    order = await facade.poll_and_apply_fill(order)
    assert (order.status, order.filled_quantity) == (OrderStatus.CANCELLED, 4)
    assert (await positions.get_by_symbol("005930")).quantity == 4


# --- 매도 한도: 미체결 매도 차감 ---


async def _facade_holding(orders, positions, kill_switch, quantity, broker):
    await positions.upsert(
        Position(trading_mode="paper", asset_class="kr_stock", symbol="005930", quantity=quantity, avg_entry_price=1)
    )
    return OrderExecutionFacade(
        uow=InMemoryUnitOfWork(), orders=orders, positions=positions,
        risk_guard=RiskGuard(kill_switch=kill_switch), broker=broker,
    )


async def test_sell_is_refused_when_open_sell_already_covers_the_holding(orders, positions, kill_switch):
    broker = FakeBroker(OrderResult(broker_order_id="b1", status="accepted"))
    facade = await _facade_holding(orders, positions, kill_switch, 10, broker)
    await facade.submit_order(symbol="005930", side="sell", asset_class="kr_stock", quantity=10, client_order_id="s1")

    with pytest.raises(RiskLimitExceededError):
        await facade.submit_order(
            symbol="005930", side="sell", asset_class="kr_stock", quantity=10, client_order_id="s2"
        )
    assert len(broker.calls) == 1


async def test_sell_of_the_remaining_quantity_is_allowed(orders, positions, kill_switch):
    """10주 보유, 미체결 매도 4주: 6주까지는 팔 수 있고 7주는 안 된다."""
    broker = FakeBroker(OrderResult(broker_order_id="b1", status="accepted"))
    facade = await _facade_holding(orders, positions, kill_switch, 10, broker)
    await facade.submit_order(symbol="005930", side="sell", asset_class="kr_stock", quantity=4, client_order_id="s1")
    with pytest.raises(RiskLimitExceededError):
        await facade.submit_order(symbol="005930", side="sell", asset_class="kr_stock", quantity=7, client_order_id="s2")
    await facade.submit_order(symbol="005930", side="sell", asset_class="kr_stock", quantity=6, client_order_id="s3")
    assert [c.quantity for c in broker.calls] == [4, 6]


async def test_rejected_sell_does_not_reduce_what_can_be_sold(orders, positions, kill_switch):
    facade = await _facade_holding(orders, positions, kill_switch, 10, FakeBroker(BrokerAPIError("rt_cd=1")))
    for cid in ("s1", "s2"):  # 두 번째도 한도가 아니라 브로커까지 가서 거부된다
        with pytest.raises(BrokerAPIError):
            await facade.submit_order(
                symbol="005930", side="sell", asset_class="kr_stock", quantity=10, client_order_id=cid
            )
