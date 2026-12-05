"""체결 확인 폴링 루프가 한 주문의 예상 못 한 오류 뒤에도 나머지 주문을 확인하는지 실제 Postgres로 확인한다.

_poll_pending_order_fills는 주문 하나에서 예외가 나면 db.rollback() 후 다음 주문으로 넘어간다.
SQLAlchemy의 rollback은 expire_on_commit 설정과 무관하게 세션의 모든 객체를 만료시킨다. 그래서
같은 세션으로 미리 읽어 둔 다음 주문의 속성(order.asset_class)을 읽는 순간 비동기 지연 로딩
(MissingGreenlet)이 일어나 루프 전체가 멈출 수 있다. 메모리 저장소 시나리오 테스트로는 드러나지 않는다.
"""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.features.broker.base import AssetClass, Balance, BrokerAdapter, OrderRequest, OrderResult
from app.features.trading import tasks
from app.features.trading.models import Order, OrderStatus
from app.features.trading.repository import SqlAlchemyOrderRepository, SqlAlchemyPositionRepository
from tests.db.test_trading_mode_db import DB_URL, _alembic, _ok, _reset_to_initial_schema
from tests.features.conftest import InMemoryDailyPnl, InMemoryKillSwitch, RecordingNotifier

pytestmark = pytest.mark.skipif(not DB_URL, reason="QUANTPILOT_TEST_DATABASE_URL not set (needs a throwaway Postgres)")


class _FirstOrderExplodesBroker(BrokerAdapter):
    asset_class = AssetClass.KR_STOCK

    def __init__(self) -> None:
        self.polled: list[str] = []

    async def place_order(self, order: OrderRequest) -> OrderResult:
        raise AssertionError("polling must not place orders")

    async def cancel_order(self, broker_order_id: str) -> OrderResult:
        raise AssertionError

    async def get_balance(self) -> Balance:
        raise AssertionError

    async def get_order_fill_status(self, broker_order_id: str, ordered_at=None) -> OrderResult:
        self.polled.append(broker_order_id)
        if broker_order_id == "ORG:1":
            raise RuntimeError("connection reset while reading response")
        return OrderResult(broker_order_id=broker_order_id, status="filled", filled_quantity=10, avg_fill_price=70_000)


async def test_unexpected_error_on_one_order_does_not_stop_the_rest(monkeypatch):
    await _reset_to_initial_schema()
    _ok(_alembic("upgrade", "head"))
    engine = create_async_engine(DB_URL)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            repo = SqlAlchemyOrderRepository(db, "paper")
            for n, symbol in ((1, "005930"), (2, "000660")):
                await repo.add(
                    Order(client_order_id=f"cid-loop-{n}", asset_class="kr_stock", symbol=symbol, side="buy",
                          order_type="market", quantity=10, status=OrderStatus.ACCEPTED, filled_quantity=0.0,
                          trading_mode="paper", broker_order_id=f"ORG:{n}")
                )

        broker = _FirstOrderExplodesBroker()
        monkeypatch.setattr(tasks, "AsyncSessionLocal", async_sessionmaker(engine, expire_on_commit=False))
        monkeypatch.setattr(tasks, "get_broker_adapter", lambda asset_class: broker)
        monkeypatch.setattr(tasks, "get_notification_service", lambda: RecordingNotifier())
        monkeypatch.setattr(tasks, "RedisKillSwitchRepository", InMemoryKillSwitch)
        monkeypatch.setattr(tasks, "RedisDailyPnlRepository", lambda mode: InMemoryDailyPnl())

        checked = await tasks._poll_pending_order_fills()

        assert broker.polled == ["ORG:1", "ORG:2"]
        assert checked == 2
        async with AsyncSession(engine) as db:
            second = await SqlAlchemyOrderRepository(db, "paper").get_by_client_order_id("cid-loop-2")
            position = await SqlAlchemyPositionRepository(db, "paper").get_by_symbol("000660")
        assert second.status == OrderStatus.FILLED
        assert position.quantity == 10
    finally:
        await engine.dispose()
