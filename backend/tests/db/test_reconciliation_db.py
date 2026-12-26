"""잔고 대조 task부터 매수 차단까지 실제 Postgres로 확인한다. 브로커, 알림, Redis만 가짜다."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.exceptions import BrokerAPIError, RiskLimitExceededError
from app.features.broker.base import AssetClass, Balance, BrokerAdapter, OrderRequest, OrderResult
from app.features.strategy.models import Strategy, StrategyStatus
from app.features.trading import tasks
from app.features.trading.models import Order, OrderStatus, Position, PositionMismatch
from app.features.trading.reconciliation import CONFIRM_AFTER
from tests.db.test_trading_mode_db import DB_URL, _alembic, _ok, _reset_to_initial_schema, _sql
from tests.features.conftest import InMemoryDailyPnl, InMemoryKillSwitch, RecordingNotifier

pytestmark = pytest.mark.skipif(not DB_URL, reason="QUANTPILOT_TEST_DATABASE_URL not set (needs a throwaway Postgres)")

T0 = datetime(2026, 12, 28, 1, 0, tzinfo=UTC)  # KST 월요일 10:00


class _Broker(BrokerAdapter):
    asset_class = AssetClass.KR_STOCK

    def __init__(self) -> None:
        self.held: dict[str, float] = {}
        self.error: Exception | None = None
        self.placed: list[str] = []

    async def place_order(self, order: OrderRequest) -> OrderResult:
        self.placed.append(order.side)
        return OrderResult(broker_order_id="ORG:1", status="accepted")

    async def cancel_order(self, broker_order_id: str) -> OrderResult:
        raise AssertionError

    async def get_balance(self) -> Balance:
        if self.error:
            raise self.error
        return Balance(cash=0, positions=dict(self.held))

    async def get_order_fill_status(self, broker_order_id: str, ordered_at=None) -> OrderResult:
        raise AssertionError


@pytest.fixture
def broker() -> _Broker:
    return _Broker()


@pytest.fixture
def notifier() -> RecordingNotifier:
    return RecordingNotifier()


@pytest.fixture
async def engine(monkeypatch, broker, notifier):
    await _reset_to_initial_schema()
    _ok(_alembic("upgrade", "head"))
    eng = create_async_engine(DB_URL)
    monkeypatch.setattr(tasks, "AsyncSessionLocal", async_sessionmaker(eng, expire_on_commit=False))
    monkeypatch.setattr(tasks, "get_broker_adapter", lambda asset_class: broker)
    monkeypatch.setattr(tasks, "get_notification_service", lambda: notifier)
    monkeypatch.setattr(tasks, "RedisKillSwitchRepository", InMemoryKillSwitch)
    monkeypatch.setattr(tasks, "RedisDailyPnlRepository", lambda mode: InMemoryDailyPnl())
    monkeypatch.setattr(tasks, "RedisOrderMetrics", lambda: None)
    try:
        yield eng
    finally:
        await eng.dispose()


async def _add(engine, *rows) -> None:
    async with AsyncSession(engine, expire_on_commit=False) as db:
        db.add_all(rows)
        await db.commit()


async def _rows(engine) -> list[PositionMismatch]:
    async with AsyncSession(engine) as db:
        return list((await db.execute(select(PositionMismatch).order_by(PositionMismatch.id))).scalars())


def _position(quantity: float, mode: str = "paper", symbol: str = "005930") -> Position:
    return Position(trading_mode=mode, asset_class="kr_stock", symbol=symbol, quantity=quantity, avg_entry_price=100)


def _order(status: str, mode: str = "paper") -> Order:
    return Order(client_order_id=f"cid-{status}-{mode}", asset_class="kr_stock", symbol="005930", side="buy",
                 order_type="market", quantity=1, status=status, filled_quantity=0.0, trading_mode=mode)


def _submit(cid: str, side: str, quantity: float):
    return tasks._submit_order(client_order_id=cid, symbol="005930", side=side, asset_class="kr_stock",
                               quantity=quantity, order_type="market", price=None, strategy_id=1)


async def test_mismatch_blocks_buys_until_quantities_match_again(engine, broker, notifier):
    strategy = Strategy(name="s", asset_class="kr_stock", symbol="005930", status=StrategyStatus.ACTIVE,
                        entry_rule={}, exit_rule={}, max_position_size=100, stop_loss_pct=0.1)
    await _add(engine, strategy, _position(10))
    broker.held = {"005930": 7}

    await tasks._reconcile_balances(T0)
    await tasks._reconcile_balances(T0 + CONFIRM_AFTER)
    with pytest.raises(RiskLimitExceededError):
        await _submit("cid-buy", "buy", 1)
    await _submit("cid-stop-loss", "sell", 10)
    assert broker.placed == ["sell"]
    # 앱은 포지션을 스스로 고치지 않는다
    assert await _sql("SELECT quantity FROM positions") == [(10.0,)]

    await _sql("UPDATE orders SET status = 'rejected'", "UPDATE positions SET quantity = 7")
    await tasks._reconcile_balances(T0 + CONFIRM_AFTER * 2)
    await _submit("cid-buy-2", "buy", 1)
    assert broker.placed == ["sell", "buy"]
    [row] = await _rows(engine)
    assert row.resolved_at is not None
    assert [e for e, _ in notifier.events] == ["balance_mismatch", "balance_match"]


@pytest.mark.parametrize("status", ["pending", "accepted", "partially_filled", "unknown"])
async def test_every_open_status_defers_the_judgement(engine, broker, status):
    await _add(engine, _position(0), _order(status))
    broker.held = {"005930": 10}
    await tasks._reconcile_balances(T0)
    assert await _rows(engine) == []


async def test_lost_first_buy_is_found_through_the_order_record(engine, broker):
    """포지션 행이 없어도 앱이 주문한 적 있는 종목은 비교한다. 주문한 적 없는 종목은 보지 않는다."""
    await _add(engine, _order(OrderStatus.REJECTED))
    broker.held = {"005930": 1, "035720": 50}
    await tasks._reconcile_balances(T0)
    assert [(r.symbol, r.app_quantity, r.broker_quantity) for r in await _rows(engine)] == [("005930", 0, 1)]


async def test_other_mode_is_neither_compared_nor_blocked(engine, broker):
    await _add(engine, _position(10, mode="live"), _order(OrderStatus.FILLED, mode="live"))
    await tasks._reconcile_balances(T0)
    assert await _rows(engine) == []


async def test_overlapping_runs_record_and_notify_once(engine, broker, notifier):
    await _add(engine, _position(10))
    await asyncio.gather(*(tasks._reconcile_balances(T0) for _ in range(3)))
    assert len(await _rows(engine)) == 1
    await asyncio.gather(*(tasks._reconcile_balances(T0 + CONFIRM_AFTER) for _ in range(3)))
    assert len(await _rows(engine)) == 1
    assert [e for e, _ in notifier.events] == ["balance_mismatch"]


@pytest.mark.parametrize("error", [BrokerAPIError("down"), RuntimeError("connection reset"), NotImplementedError()])
async def test_one_broker_failing_does_not_stop_the_other(engine, broker, monkeypatch, error):
    """paper 코인은 조회할 잔고가 없고(NotImplementedError), 조회 실패는 다음 주기에 다시 한다."""
    await _add(engine, _position(10), Position(trading_mode="paper", asset_class="crypto", symbol="KRW-BTC",
                                               quantity=1, avg_entry_price=1))
    failing = _Broker()
    failing.error = error
    monkeypatch.setattr(tasks, "get_broker_adapter", lambda a: broker if a is AssetClass.KR_STOCK else failing)
    await tasks._reconcile_balances(T0)
    broker.error, failing.error = error, None
    await tasks._reconcile_balances(T0)
    assert sorted(r.symbol for r in await _rows(engine)) == ["005930", "KRW-BTC"]


async def test_stocks_are_not_compared_outside_hours(engine, broker):
    await _add(engine, _position(10))
    await tasks._reconcile_balances(T0 + timedelta(hours=12))
    assert await _rows(engine) == []


async def test_migration_adds_the_table_next_to_existing_data(engine):
    await _add(engine, _position(10))
    _ok(_alembic("downgrade", "-1"))
    _ok(_alembic("upgrade", "head"))
    assert await _sql("SELECT quantity FROM positions") == [(10.0,)]
