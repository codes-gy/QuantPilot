"""증권사 잔고 대조 판단 테스트. 저장소는 메모리, 브로커는 정해 둔 잔고를 돌려주는 가짜다.

실제 Postgres 저장소와 주문 차단까지 이은 확인은 tests/db/test_reconciliation_db.py에 있다.
"""

from datetime import UTC, datetime, timedelta

import pytest

from app.core.exceptions import BrokerAPIError, RiskLimitExceededError
from app.features.broker.base import AssetClass, Balance, OrderResult
from app.features.risk.guard import RiskGuard
from app.features.trading.facade import OrderExecutionFacade
from app.features.trading.models import Position, PositionMismatch
from app.features.trading.ports import HoldingsSnapshot, PositionMismatchRepository
from app.features.trading.reconciliation import CONFIRM_AFTER, BalanceReconciler, in_reconcile_hours
from tests.features.test_order_execution_facade import (
    FakeBroker,
    InMemoryOrderRepository,
    InMemoryPositionRepository,
    InMemoryUnitOfWork,
)

T0 = datetime(2026, 12, 28, 1, 0)  # UTC naive, KST 월요일 10:00
STOCK = AssetClass.KR_STOCK


class FakeMismatches(PositionMismatchRepository):
    def __init__(self) -> None:
        self.quantities: dict[str, float] = {}
        self.open_orders: set[str] = set()
        self.known: set[str] = set()
        self.rows: list[PositionMismatch] = []

    async def snapshot(self, asset_class: str) -> HoldingsSnapshot:
        return HoldingsSnapshot(dict(self.quantities), set(self.open_orders), self.known | set(self.quantities))

    async def get_open(self, symbol: str) -> PositionMismatch | None:
        return next((r for r in self.rows if r.symbol == symbol and r.resolved_at is None), None)

    async def add(self, mismatch: PositionMismatch) -> None:
        self.rows.append(mismatch)

    async def discard(self, mismatch: PositionMismatch) -> None:
        self.rows.remove(mismatch)


class World:
    def __init__(self, notifier) -> None:
        self.repo = FakeMismatches()
        self.notifier = notifier
        self.held: dict[str, float] = {}
        self.error: Exception | None = None
        self.calls = 0
        self.during_call = lambda: None
        self.reconciler = BalanceReconciler(self.repo, InMemoryUnitOfWork(), notifier, "live")

    async def get_balance(self) -> Balance:
        self.calls += 1
        if self.error:
            raise self.error
        self.during_call()
        return Balance(cash=0, positions=dict(self.held))

    async def check(self, at: timedelta = timedelta(0), asset_class=STOCK) -> None:
        await self.reconciler.reconcile(self, asset_class, T0 + at)

    @property
    def confirmed(self) -> list[str]:
        return [r.symbol for r in self.repo.rows if r.confirmed_at and not r.resolved_at]

    @property
    def events(self) -> list[str]:
        return [e for e, _ in self.notifier.events]


@pytest.fixture
def world(notifier) -> World:
    return World(notifier)


async def _confirm(world: World, app: float, broker: float) -> None:
    world.repo.quantities, world.held = {"005930": app}, {"005930": broker} if broker else {}
    await world.check()
    await world.check(CONFIRM_AFTER)


async def test_matching_balance_records_nothing(world):
    world.repo.quantities = {"005930": 10}
    world.held = {"005930": 10}
    await world.check()
    await world.check(CONFIRM_AFTER)
    assert (world.repo.rows, world.events) == ([], [])


@pytest.mark.parametrize("app, broker", [(10, 7), (10, 0), (10, 14), (0, 10)])
async def test_same_difference_seen_again_is_confirmed_and_notified_once(world, app, broker):
    """0주와 10주: 매수 체결이 앱에 빠진 경우. 매도 뒤라 포지션 행은 남아 있다."""
    await _confirm(world, app, broker)
    await world.check(CONFIRM_AFTER * 2)

    [row] = world.repo.rows
    assert (row.app_quantity, row.broker_quantity, row.confirmed_at) == (app, broker, T0 + CONFIRM_AFTER)
    assert world.events == ["balance_mismatch"]
    assert "005930" in world.notifier.events[0][1]


async def test_first_sight_does_not_block(world):
    world.repo.quantities, world.held = {"005930": 10}, {"005930": 7}
    await world.check()
    await world.check(CONFIRM_AFTER - timedelta(seconds=1))  # 겹치거나 밀린 실행이 곧바로 확정하지 않는다
    assert world.confirmed == []
    assert world.events == []


async def test_difference_that_goes_away_leaves_no_trace(world):
    world.repo.quantities, world.held = {"005930": 10}, {}
    await world.check()
    world.held = {"005930": 10}
    await world.check(CONFIRM_AFTER)
    assert (world.repo.rows, world.events) == ([], [])


async def test_changed_difference_starts_over(world):
    world.repo.quantities, world.held = {"005930": 10}, {"005930": 7}
    await world.check()
    world.held = {"005930": 5}
    await world.check(CONFIRM_AFTER)
    assert world.confirmed == []
    await world.check(CONFIRM_AFTER * 2)
    assert world.confirmed == ["005930"]


async def test_symbol_with_an_open_order_is_not_judged(world):
    """체결이 앱에 반영되기 전의 차이로 막지 않는다. 주문이 끝나면 처음부터 다시 센다."""
    world.repo.quantities, world.held = {"005930": 0}, {"005930": 10}
    await world.check()
    world.repo.open_orders = {"005930"}
    await world.check(CONFIRM_AFTER)
    assert world.repo.rows == []
    world.repo.open_orders = set()
    await world.check(CONFIRM_AFTER * 2)
    assert world.confirmed == []


async def test_order_or_fill_during_the_balance_call_is_not_judged(world):
    world.repo.quantities, world.held = {"005930": 0, "000660": 0}, {"005930": 10, "000660": 5}

    def trade():
        world.repo.quantities["005930"] = 10  # 조회하는 사이 체결 반영
        world.repo.open_orders = {"000660"}  # 조회하는 사이 새 주문

    world.during_call = trade
    await world.check()
    assert world.repo.rows == []


async def test_holdings_the_app_never_traded_are_ignored(world):
    world.repo.quantities, world.held = {"005930": 10}, {"005930": 10, "035720": 50}
    await world.check()
    await world.check(CONFIRM_AFTER)
    assert world.repo.rows == []


async def test_no_app_record_means_no_broker_call(world):
    """코인을 쓰지 않는 사용자의 빈 업비트 키로 조회해 오류를 남기지 않는다."""
    await world.check(asset_class=AssetClass.CRYPTO)
    assert world.calls == 0


async def test_failed_lookup_changes_nothing(world):
    """조회 실패로 새로 막지도, 이미 막은 것을 풀지도 않는다."""
    await _confirm(world, 10, 7)
    world.error = BrokerAPIError("down")
    with pytest.raises(BrokerAPIError):
        await world.check(CONFIRM_AFTER * 2)
    assert world.confirmed == ["005930"]
    assert world.events == ["balance_mismatch"]


async def test_match_releases_the_block_and_keeps_the_record(world):
    await _confirm(world, 10, 7)
    world.repo.quantities = {"005930": 7}  # 사람이 positions를 고쳤다
    await world.check(CONFIRM_AFTER * 2)
    [row] = world.repo.rows
    assert row.resolved_at == T0 + CONFIRM_AFTER * 2
    assert world.events == ["balance_mismatch", "balance_match"]


async def test_open_order_does_not_release_a_confirmed_block(world):
    await _confirm(world, 10, 7)
    world.repo.open_orders = {"005930"}
    world.held = {"005930": 10}
    await world.check(CONFIRM_AFTER * 2)
    assert world.confirmed == ["005930"]


async def test_float_noise_is_not_a_difference(world):
    world.repo.quantities, world.held = {"KRW-BTC": 0.1 + 0.2}, {"KRW-BTC": 0.3}
    await world.check(asset_class=AssetClass.CRYPTO)
    assert world.repo.rows == []


@pytest.mark.parametrize(
    "asset_class, kst, expected",
    [
        (STOCK, datetime(2026, 12, 28, 8, 0), True),
        (STOCK, datetime(2026, 12, 28, 17, 59), True),
        (STOCK, datetime(2026, 12, 28, 7, 59), False),
        (STOCK, datetime(2026, 12, 28, 18, 0), False),
        (STOCK, datetime(2026, 12, 27, 10, 0), False),  # 일요일
        (AssetClass.CRYPTO, datetime(2026, 12, 27, 3, 0), True),
    ],
)
def test_reconcile_hours(asset_class, kst, expected):
    assert in_reconcile_hours(asset_class, (kst - timedelta(hours=9)).replace(tzinfo=UTC)) is expected


async def test_confirmed_mismatch_blocks_buys_but_not_sells(kill_switch):
    positions = InMemoryPositionRepository()
    positions.mismatched = {"005930"}
    await positions.upsert(
        Position(trading_mode="paper", asset_class="kr_stock", symbol="005930", quantity=5, avg_entry_price=1)
    )
    broker = FakeBroker(OrderResult(broker_order_id="b1", status="accepted"))
    facade = OrderExecutionFacade(
        uow=InMemoryUnitOfWork(), orders=InMemoryOrderRepository(), positions=positions,
        risk_guard=RiskGuard(kill_switch=kill_switch), broker=broker,
    )
    with pytest.raises(RiskLimitExceededError, match="balance"):
        await facade.submit_order(symbol="005930", side="buy", asset_class="kr_stock", quantity=1, max_position_size=10)
    await facade.submit_order(symbol="005930", side="sell", asset_class="kr_stock", quantity=5)
    await facade.submit_order(symbol="000660", side="buy", asset_class="kr_stock", quantity=1, max_position_size=10)
    assert [(c.symbol, c.side) for c in broker.calls] == [("005930", "sell"), ("000660", "buy")]
