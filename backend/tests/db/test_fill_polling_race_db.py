"""체결 확인 폴링이 겹쳐 돌 때 같은 체결이 한 번만 반영되는지 실제 Postgres로 확인한다 (M3).

두 워커가 각자 DB 세션으로 같은 주문(filled_quantity=0)을 읽고, 브로커가 둘 다에게 '10주 체결'을
알려 주는 상황을 asyncio.gather로 동시에 실행한다. 실행 조건은 test_trading_mode_db.py와 같다.
"""

import asyncio

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.features.broker.base import AssetClass, Balance, BrokerAdapter, OrderRequest, OrderResult
from app.features.risk.guard import RiskGuard
from app.features.trading.facade import OrderExecutionFacade
from app.features.trading.models import Order, OrderStatus, Position
from app.features.trading.repository import (
    SqlAlchemyOrderRepository,
    SqlAlchemyPositionRepository,
    SqlAlchemyTradingUnitOfWork,
)
from tests.db.test_trading_mode_db import DB_URL, _alembic, _ok, _reset_to_initial_schema
from tests.features.conftest import InMemoryDailyPnl, InMemoryKillSwitch

pytestmark = pytest.mark.skipif(not DB_URL, reason="QUANTPILOT_TEST_DATABASE_URL not set (needs a throwaway Postgres)")


class _SlowFilledBroker(BrokerAdapter):
    """두 폴링이 모두 주문을 읽고 체결 조회까지 온 뒤에야 응답하는 브로커 — 겹침을 확정적으로 만든다."""

    asset_class = AssetClass.KR_STOCK

    def __init__(self, barrier: asyncio.Barrier) -> None:
        self._barrier = barrier

    async def place_order(self, order: OrderRequest) -> OrderResult:
        raise AssertionError("polling must not place orders")

    async def cancel_order(self, broker_order_id: str) -> OrderResult:
        raise AssertionError

    async def get_balance(self) -> Balance:
        raise AssertionError

    async def get_order_fill_status(self, broker_order_id: str, ordered_at=None) -> OrderResult:
        await self._barrier.wait()
        return OrderResult(broker_order_id=broker_order_id, status="filled", filled_quantity=10, avg_fill_price=70_000)


async def _poll_once(engine, daily_pnl, barrier) -> None:
    async with AsyncSession(engine, expire_on_commit=False) as db:
        orders = SqlAlchemyOrderRepository(db, "paper")
        facade = OrderExecutionFacade(uow=SqlAlchemyTradingUnitOfWork(db), 
            orders=orders,
            positions=SqlAlchemyPositionRepository(db, "paper"),
            risk_guard=RiskGuard(kill_switch=InMemoryKillSwitch(), daily_pnl=daily_pnl),
            broker=_SlowFilledBroker(barrier),
        )
        for order in await orders.list_pending():
            await facade.poll_and_apply_fill(order)


@pytest.mark.parametrize("side, held_before, expected_after", [("buy", 0, 10), ("sell", 30, 20)])
async def test_overlapping_polls_settle_one_fill_once(side, held_before, expected_after):
    await _reset_to_initial_schema()
    _ok(_alembic("upgrade", "head"))
    engine = create_async_engine(DB_URL)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            if held_before:
                await SqlAlchemyPositionRepository(db, "paper").upsert(
                    Position(trading_mode="paper", asset_class="kr_stock", symbol="005930",
                             quantity=held_before, avg_entry_price=60_000)
                )
            await SqlAlchemyOrderRepository(db, "paper").add(
                Order(client_order_id=f"cid-race-{side}", asset_class="kr_stock", symbol="005930", side=side,
                      order_type="market", quantity=10, status=OrderStatus.ACCEPTED, filled_quantity=0.0,
                      trading_mode="paper", broker_order_id="ORG:1")
            )

        daily_pnl = InMemoryDailyPnl()
        barrier = asyncio.Barrier(2)
        await asyncio.wait_for(
            asyncio.gather(_poll_once(engine, daily_pnl, barrier), _poll_once(engine, daily_pnl, barrier)), 30
        )

        async with AsyncSession(engine) as db:
            position = await SqlAlchemyPositionRepository(db, "paper").get_by_symbol("005930")
            order = await SqlAlchemyOrderRepository(db, "paper").get_by_client_order_id(f"cid-race-{side}")
        assert order.status == OrderStatus.FILLED
        assert order.filled_quantity == 10
        assert position.quantity == expected_after
        if side == "sell":
            assert await daily_pnl.get_today_realized_pnl() == pytest.approx(10 * 10_000)  # 한 번만 기록
    finally:
        await engine.dispose()
