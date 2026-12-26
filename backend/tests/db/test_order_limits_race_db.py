"""한도 확인과 주문 기록이 종목 단위 잠금 안에서 함께 일어나는지 실제 Postgres로 확인한다.

큐에 밀린 주문 task 여러 개가 워커 프로세스들에서 동시에 실행되는 상황을 asyncio.gather로 만든다. 한도를
읽은 직후 잠깐 멈추게 해서, 잠금이 없으면 두 작업이 같은 "아직 주문 없음"을 보고 둘 다 통과하게 한다.
주문 task의 실제 조립(tasks.py)을 그대로 쓰고 브로커와 Redis만 가짜다.
"""

import asyncio

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.exceptions import RiskLimitExceededError
from app.features.broker.base import AssetClass, Balance, BrokerAdapter, OrderRequest, OrderResult
from app.features.strategy.models import Strategy, StrategyStatus
from app.features.trading import tasks
from app.features.trading.models import Order, OrderStatus, Position
from app.features.trading.repository import SqlAlchemyOrderRepository, SqlAlchemyPositionRepository
from tests.db.test_trading_mode_db import DB_URL, _alembic, _ok, _reset_to_initial_schema
from tests.features.conftest import InMemoryDailyPnl, InMemoryKillSwitch, RecordingNotifier

pytestmark = pytest.mark.skipif(not DB_URL, reason="QUANTPILOT_TEST_DATABASE_URL not set (needs a throwaway Postgres)")

_PAUSE = 0.3


class _Broker(BrokerAdapter):
    asset_class = AssetClass.KR_STOCK

    def __init__(self) -> None:
        self.placed: list[OrderRequest] = []

    async def place_order(self, order: OrderRequest) -> OrderResult:
        self.placed.append(order)
        return OrderResult(broker_order_id=f"ORG:{len(self.placed)}", status="accepted")

    async def cancel_order(self, broker_order_id: str) -> OrderResult:
        raise AssertionError

    async def get_balance(self) -> Balance:
        raise AssertionError

    async def get_order_fill_status(self, broker_order_id: str, ordered_at=None) -> OrderResult:
        return OrderResult(broker_order_id=broker_order_id, status="filled", filled_quantity=10, avg_fill_price=100)


class _SlowReadOrders(SqlAlchemyOrderRepository):
    async def open_buy_quantity(self, symbol: str) -> float:
        value = await super().open_buy_quantity(symbol)
        await asyncio.sleep(_PAUSE)
        return value

    async def open_sell_quantity(self, symbol: str) -> float:
        value = await super().open_sell_quantity(symbol)
        await asyncio.sleep(_PAUSE)
        return value


class _SlowReadPositions(SqlAlchemyPositionRepository):
    async def get_by_symbol(self, symbol: str) -> Position | None:
        value = await super().get_by_symbol(symbol)
        await asyncio.sleep(_PAUSE)
        return value


@pytest.fixture
def broker() -> _Broker:
    return _Broker()


@pytest.fixture
async def engine(monkeypatch, broker):
    await _reset_to_initial_schema()
    _ok(_alembic("upgrade", "head"))
    eng = create_async_engine(DB_URL)
    monkeypatch.setattr(tasks, "AsyncSessionLocal", async_sessionmaker(eng, expire_on_commit=False))
    monkeypatch.setattr(tasks, "get_broker_adapter", lambda asset_class: broker)
    monkeypatch.setattr(tasks, "get_notification_service", lambda: RecordingNotifier())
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


def _strategy(symbol: str = "005930") -> Strategy:
    return Strategy(
        name=symbol, asset_class="kr_stock", symbol=symbol, status=StrategyStatus.ACTIVE,
        entry_rule={}, exit_rule={}, max_position_size=10, stop_loss_pct=0.1,
    )


def _position(symbol: str = "005930") -> Position:
    return Position(trading_mode="paper", asset_class="kr_stock", symbol=symbol, quantity=10, avg_entry_price=100)


def _submit(cid: str, side: str, *, symbol: str = "005930", strategy_id: int | None = 1):
    return tasks._submit_order(
        client_order_id=cid, symbol=symbol, side=side, asset_class="kr_stock", quantity=10,
        order_type="market", price=None, strategy_id=strategy_id,
    )


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_queued_duplicates_running_together_send_one_order(engine, broker, monkeypatch, side):
    """한도 10주에 10주 매수 3건, 10주 보유에 10주 매도 3건이 동시에 실행돼도 1건만 나가야 한다."""
    await _add(engine, _strategy(), *([_position()] if side == "sell" else []))
    monkeypatch.setattr(tasks, "SqlAlchemyOrderRepository", _SlowReadOrders)

    results = await asyncio.wait_for(
        asyncio.gather(*(_submit(f"cid-{side}-{n}", side) for n in range(3)), return_exceptions=True), 30
    )

    assert len(broker.placed) == 1
    assert sum(isinstance(r, RiskLimitExceededError) for r in results) == 2
    async with AsyncSession(engine) as db:
        assert len(await SqlAlchemyOrderRepository(db, "paper").list_recent()) == 1


async def test_same_key_running_twice_sends_one_order(engine, broker, monkeypatch):
    """같은 task가 두 번 전달돼 동시에 실행돼도 두 번째는 기존 주문을 돌려받는다."""
    await _add(engine, _strategy())
    monkeypatch.setattr(tasks, "SqlAlchemyOrderRepository", _SlowReadOrders)
    results = await asyncio.wait_for(asyncio.gather(_submit("cid-same", "buy"), _submit("cid-same", "buy")), 30)
    assert results == ["cid-same", "cid-same"]
    assert len(broker.placed) == 1


async def test_fill_settled_during_the_check_is_not_missed(engine, broker, monkeypatch):
    """보유 수량(0)과 미체결 매수를 읽는 사이에 앞선 매수 10주가 체결로 확정되면, 잠금 없이는 보유에도
    미체결에도 안 잡혀 한도(10주)를 넘겨 산다."""
    await _add(
        engine, _strategy(),
        Order(client_order_id="cid-open", asset_class="kr_stock", symbol="005930", side="buy", order_type="market",
              quantity=10, status=OrderStatus.ACCEPTED, filled_quantity=0.0, trading_mode="paper",
              broker_order_id="ORG:0"),
    )
    monkeypatch.setattr(tasks, "SqlAlchemyPositionRepository", _SlowReadPositions)

    async def settle():
        await asyncio.sleep(_PAUSE / 3)
        monkeypatch.setattr(tasks, "SqlAlchemyPositionRepository", SqlAlchemyPositionRepository)
        await tasks._poll_pending_order_fills()

    result, _ = await asyncio.wait_for(
        asyncio.gather(_submit("cid-second", "buy"), settle(), return_exceptions=True), 30
    )

    assert isinstance(result, RiskLimitExceededError)
    assert broker.placed == []
    async with AsyncSession(engine) as db:
        assert (await SqlAlchemyPositionRepository(db, "paper").get_by_symbol("005930")).quantity == 10


async def test_other_symbols_are_not_blocked_and_refusal_releases_the_lock(engine, broker):
    """한 종목의 잠금이 다른 종목 주문을 막지 않고, 거부된 주문은 잠금을 남기지 않는다."""
    await _add(engine, _position("000660"), _position("005930"))
    async with AsyncSession(engine) as holder:
        await tasks.SqlAlchemyTradingUnitOfWork(holder).lock_symbol("005930")
        await asyncio.wait_for(_submit("cid-other", "sell", symbol="000660", strategy_id=None), 5)
        blocked = asyncio.create_task(_submit("cid-blocked", "sell", strategy_id=None))
        await asyncio.sleep(_PAUSE)
        assert not blocked.done()
        await holder.rollback()
    await asyncio.wait_for(blocked, 5)

    with pytest.raises(RiskLimitExceededError):
        await _submit("cid-over", "sell", strategy_id=None)
    async with AsyncSession(engine) as db:
        await asyncio.wait_for(tasks.SqlAlchemyTradingUnitOfWork(db).lock_symbol("005930"), 5)
