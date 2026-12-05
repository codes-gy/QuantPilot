"""체결 반영(주문 행 + 포지션)이 원자적인지 실제 Postgres로 확인한다.

프로세스가 주문 행을 쓴 뒤, 포지션을 쓰기 전에 죽는 상황을 흉내 낸다: 포지션 저장 중에 BaseException
(`_ProcessDied`)을 던져 아무 except도 잡지 못하게 하고, 세션은 커밋 없이 닫힌다(연결이 끊긴 프로세스와 같음).

- 폴링 경로: 죽은 뒤 다음 폴링이 같은 체결을 다시 보고 포지션에 반영해야 한다 (체결이 빠지면 안 됨).
- 제출 경로(즉시 체결): 주문이 FILLED인데 포지션은 그대로인 상태가 남으면 안 된다. 그러면 러너가
  아직 보유 중이라고 보고 같은 수량을 다시 판다. 실제 Celery task 조립(tasks.py)을 그대로 쓴다.
"""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.features.broker.base import AssetClass, Balance, BrokerAdapter, OrderRequest, OrderResult
from app.features.trading import tasks
from app.features.trading.models import Order, OrderStatus, Position
from app.features.trading.repository import SqlAlchemyOrderRepository, SqlAlchemyPositionRepository
from tests.db.test_trading_mode_db import DB_URL, _alembic, _ok, _reset_to_initial_schema
from tests.features.conftest import InMemoryDailyPnl, InMemoryKillSwitch, RecordingNotifier

pytestmark = pytest.mark.skipif(not DB_URL, reason="QUANTPILOT_TEST_DATABASE_URL not set (needs a throwaway Postgres)")


class _ProcessDied(BaseException):
    """프로세스 강제 종료 흉내. Exception이 아니라서 루프의 except Exception에 잡히지 않는다."""


class _FilledBroker(BrokerAdapter):
    asset_class = AssetClass.KR_STOCK

    async def place_order(self, order: OrderRequest) -> OrderResult:
        return OrderResult(broker_order_id="ORG:9", status="filled", filled_quantity=order.quantity,
                           avg_fill_price=75_000)

    async def cancel_order(self, broker_order_id: str) -> OrderResult:
        raise AssertionError

    async def get_balance(self) -> Balance:
        raise AssertionError

    async def get_order_fill_status(self, broker_order_id: str, ordered_at=None) -> OrderResult:
        return OrderResult(broker_order_id=broker_order_id, status="filled", filled_quantity=10, avg_fill_price=70_000)


class _DyingPositionRepository(SqlAlchemyPositionRepository):
    async def upsert(self, position: Position) -> Position:
        raise _ProcessDied()


@pytest.fixture
async def engine(monkeypatch):
    await _reset_to_initial_schema()
    _ok(_alembic("upgrade", "head"))
    eng = create_async_engine(DB_URL)
    monkeypatch.setattr(tasks, "AsyncSessionLocal", async_sessionmaker(eng, expire_on_commit=False))
    monkeypatch.setattr(tasks, "get_broker_adapter", lambda asset_class: _FilledBroker())
    monkeypatch.setattr(tasks, "get_notification_service", lambda: RecordingNotifier())
    monkeypatch.setattr(tasks, "RedisKillSwitchRepository", InMemoryKillSwitch)
    monkeypatch.setattr(tasks, "RedisDailyPnlRepository", lambda mode: InMemoryDailyPnl())
    try:
        yield eng
    finally:
        await eng.dispose()


async def _read(engine, client_order_id: str, symbol: str):
    async with AsyncSession(engine) as db:
        order = await SqlAlchemyOrderRepository(db, "paper").get_by_client_order_id(client_order_id)
        position = await SqlAlchemyPositionRepository(db, "paper").get_by_symbol(symbol)
        blocked = await SqlAlchemyOrderRepository(db, "paper").has_open_order(symbol)
    return order, position, blocked


async def test_fill_seen_by_a_poll_that_dies_before_writing_the_position_is_not_lost(engine, monkeypatch):
    async with AsyncSession(engine, expire_on_commit=False) as db:
        await SqlAlchemyOrderRepository(db, "paper").add(
            Order(client_order_id="cid-atomic-poll", asset_class="kr_stock", symbol="005930", side="buy",
                  order_type="market", quantity=10, status=OrderStatus.ACCEPTED, filled_quantity=0.0,
                  trading_mode="paper", broker_order_id="ORG:1")
        )

    monkeypatch.setattr(tasks, "SqlAlchemyPositionRepository", _DyingPositionRepository)
    with pytest.raises(_ProcessDied):
        await tasks._poll_pending_order_fills()

    # 재시작한 워커의 다음 폴링
    monkeypatch.setattr(tasks, "SqlAlchemyPositionRepository", SqlAlchemyPositionRepository)
    await tasks._poll_pending_order_fills()

    order, position, _ = await _read(engine, "cid-atomic-poll", "005930")
    assert order.status == OrderStatus.FILLED
    assert position is not None and position.quantity == 10


async def test_immediate_fill_is_never_recorded_without_its_position_change(engine, monkeypatch):
    async with AsyncSession(engine, expire_on_commit=False) as db:
        await SqlAlchemyPositionRepository(db, "paper").upsert(
            Position(trading_mode="paper", asset_class="kr_stock", symbol="005930", quantity=10, avg_entry_price=70_000)
        )
        await db.commit()

    monkeypatch.setattr(tasks, "SqlAlchemyPositionRepository", _DyingPositionRepository)
    with pytest.raises(_ProcessDied):
        await tasks._submit_order(client_order_id="cid-atomic-sell", symbol="005930", side="sell",
                                  asset_class="kr_stock", quantity=10, order_type="market", price=None,
                                  strategy_id=None)

    order, position, blocked = await _read(engine, "cid-atomic-sell", "005930")
    # 포지션 변경이 저장되지 않았다면 주문도 FILLED로 남으면 안 된다. 주문 행은 브로커 호출 전 기록(PENDING)으로
    # 남고, 사람이 정리할 때까지 그 종목 신규 주문을 막는다 (runbook 4절).
    assert position.quantity == 10
    assert order.status != OrderStatus.FILLED
    assert blocked
