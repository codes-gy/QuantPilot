"""paper/live 모드 분리 — DB 없이 확인할 수 있는 부분.

실제 SQL 필터와 마이그레이션은 tests/db/test_trading_mode_db.py(Postgres 필요)에서 검증한다.
"""

import pytest

from app.features.broker.base import OrderResult
from app.features.risk.guard import RiskGuard
from app.features.risk.redis_repository import RedisDailyPnlRepository, _today_key
from app.features.trading.facade import OrderExecutionFacade
from app.features.trading.models import Position
from app.features.trading.repository import SqlAlchemyOrderRepository, SqlAlchemyPositionRepository
from tests.features.test_order_execution_facade import (
    FakeBroker,
    InMemoryOrderRepository,
    InMemoryPositionRepository,
    InMemoryUnitOfWork,
)


async def test_position_created_by_fill_is_tagged_with_order_trading_mode(kill_switch):
    positions = InMemoryPositionRepository()
    broker = FakeBroker(OrderResult(broker_order_id="b1", status="filled", filled_quantity=3, avg_fill_price=1_000))
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), 
        orders=InMemoryOrderRepository(),
        positions=positions,
        risk_guard=RiskGuard(kill_switch=kill_switch),
        broker=broker,
    )

    await facade.submit_order(
        symbol="005930", side="buy", asset_class="kr_stock", quantity=3,
        trading_mode="live", max_position_size=10,
    )

    assert (await positions.get_by_symbol("005930")).trading_mode == "live"


def test_daily_pnl_keys_are_separated_by_trading_mode():
    paper, live = _today_key("paper"), _today_key("live")
    assert paper != live
    assert paper.startswith("daily_pnl:paper:")
    assert live.startswith("daily_pnl:live:")


def test_daily_pnl_repository_requires_trading_mode():
    with pytest.raises(TypeError):
        RedisDailyPnlRepository()  # type: ignore[call-arg]


@pytest.mark.parametrize("repo_cls", [SqlAlchemyOrderRepository, SqlAlchemyPositionRepository])
def test_sqlalchemy_repositories_require_trading_mode(repo_cls):
    """모드를 빠뜨린 조립 코드가 조용히 두 모드의 데이터를 섞어 읽지 않도록 필수 인자로 둔다."""
    with pytest.raises(TypeError):
        repo_cls(db=None)  # type: ignore[call-arg]


@pytest.mark.parametrize("mode", ["", "PAPER", "real"])
def test_sqlalchemy_repositories_reject_unknown_trading_mode(mode):
    with pytest.raises(ValueError):
        SqlAlchemyPositionRepository(db=None, trading_mode=mode)


async def test_position_repository_refuses_to_write_other_mode_position():
    repo = SqlAlchemyPositionRepository(db=None, trading_mode="live")
    with pytest.raises(ValueError):
        await repo.upsert(
            Position(asset_class="kr_stock", symbol="005930", quantity=1, avg_entry_price=1, trading_mode="paper")
        )
