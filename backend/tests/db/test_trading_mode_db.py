"""paper/live 분리 마이그레이션과 저장소 필터를 실제 Postgres로 검증한다.

QUANTPILOT_TEST_DATABASE_URL(비어 있는 테스트 전용 DB)이 있을 때만 실행된다 — 이 테스트는
스키마를 base까지 내렸다가 다시 올리므로 운영/개발 DB를 절대 가리키면 안 된다.

    docker run -d --rm --name qp-test-pg -e POSTGRES_USER=qp -e POSTGRES_PASSWORD=qp \
        -e POSTGRES_DB=qp -p 127.0.0.1:55433:5432 postgres:16-alpine
    QUANTPILOT_TEST_DATABASE_URL=postgresql+asyncpg://qp:qp@127.0.0.1:55433/qp pytest tests/db
"""

import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.features.trading.models import Order, OrderStatus, Position
from app.features.trading.repository import SqlAlchemyOrderRepository, SqlAlchemyPositionRepository

DB_URL = os.environ.get("QUANTPILOT_TEST_DATABASE_URL")
BACKEND_DIR = Path(__file__).resolve().parents[2]
INITIAL_REVISION = "85ea531eb367"

pytestmark = pytest.mark.skipif(not DB_URL, reason="QUANTPILOT_TEST_DATABASE_URL not set (needs a throwaway Postgres)")


def _alembic(*args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, DATABASE_URL=DB_URL or "", PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_DIR, env=env, capture_output=True, text=True, encoding="utf-8", timeout=120,
    )


def _ok(proc: subprocess.CompletedProcess) -> None:
    assert proc.returncode == 0, proc.stdout + proc.stderr


async def _sql(*statements: str) -> list:
    engine = create_async_engine(DB_URL)
    rows: list = []
    try:
        async with engine.begin() as conn:
            for stmt in statements:
                result = await conn.execute(text(stmt))
                if result.returns_rows:
                    rows = [tuple(r) for r in result.all()]
    finally:
        await engine.dispose()
    return rows


_INSERT_POSITION = (
    "INSERT INTO positions (asset_class, symbol, quantity, avg_entry_price, updated_at) "
    "VALUES ('kr_stock', '005930', 10, 70000, now())"
)


def _insert_order(mode: str, cid: str) -> str:
    return (
        "INSERT INTO orders (client_order_id, asset_class, symbol, side, order_type, quantity, status, "
        f"filled_quantity, trading_mode, created_at, updated_at) VALUES ('{cid}', 'kr_stock', '005930', "
        f"'buy', 'market', 10, 'filled', 10, '{mode}', now(), now())"
    )


async def _reset_to_initial_schema() -> None:
    # 이전 테스트가 남긴 데이터/스키마를 통째로 지운다 (테스트 전용 DB라서 가능한 방식).
    await _sql("DROP SCHEMA public CASCADE", "CREATE SCHEMA public")
    _ok(_alembic("upgrade", INITIAL_REVISION))


# --- 마이그레이션 ---


async def test_migration_labels_existing_positions_paper_when_db_never_traded_live():
    await _reset_to_initial_schema()
    await _sql(_INSERT_POSITION, _insert_order("paper", "cid-paper"))

    _ok(_alembic("upgrade", "head"))

    assert await _sql("SELECT symbol, trading_mode FROM positions") == [("005930", "paper")]


async def test_migration_refuses_to_guess_when_db_has_live_orders_and_positions():
    await _reset_to_initial_schema()
    await _sql(_INSERT_POSITION, _insert_order("live", "cid-live"))

    proc = _alembic("upgrade", "head")

    assert proc.returncode != 0
    assert "existing_positions_mode" in proc.stdout + proc.stderr
    # 실패한 마이그레이션은 아무것도 바꾸지 않아야 한다 (트랜잭션 롤백)
    cols = await _sql(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'positions' "
        "AND column_name = 'trading_mode'"
    )
    assert cols == []


async def test_migration_uses_operator_choice_for_existing_positions():
    await _reset_to_initial_schema()
    await _sql(_INSERT_POSITION, _insert_order("live", "cid-live"))

    _ok(_alembic("-x", "existing_positions_mode=live", "upgrade", "head"))

    assert await _sql("SELECT symbol, trading_mode FROM positions") == [("005930", "live")]


async def test_migration_downgrade_refuses_when_symbol_held_in_both_modes():
    await _reset_to_initial_schema()
    _ok(_alembic("upgrade", "head"))
    await _sql(
        "INSERT INTO positions (trading_mode, asset_class, symbol, quantity, avg_entry_price, updated_at) "
        "VALUES ('paper', 'kr_stock', '005930', 1, 1, now()), ('live', 'kr_stock', '005930', 1, 1, now())"
    )

    proc = _alembic("downgrade", INITIAL_REVISION)

    assert proc.returncode != 0
    assert "both paper and live" in proc.stdout + proc.stderr


async def test_migration_downgrade_round_trip_on_empty_tables():
    await _reset_to_initial_schema()
    _ok(_alembic("upgrade", "head"))
    _ok(_alembic("downgrade", INITIAL_REVISION))
    _ok(_alembic("upgrade", "head"))


# --- 저장소 필터 ---


@pytest.fixture
async def session():
    await _reset_to_initial_schema()
    _ok(_alembic("upgrade", "head"))
    engine = create_async_engine(DB_URL)
    async with AsyncSession(engine, expire_on_commit=False) as db:
        yield db
    await engine.dispose()


def _order(cid: str, mode: str, *, status: OrderStatus, broker_order_id: str | None, side: str = "buy",
           quantity: float = 10, created_at: datetime | None = None) -> Order:
    return Order(
        client_order_id=cid, asset_class="kr_stock", symbol="005930", side=side, order_type="market",
        quantity=quantity, status=status, filled_quantity=0.0, trading_mode=mode,
        broker_order_id=broker_order_id, created_at=created_at or datetime.utcnow(),
    )


async def test_positions_are_separated_by_mode(session):
    paper = SqlAlchemyPositionRepository(session, trading_mode="paper")
    live = SqlAlchemyPositionRepository(session, trading_mode="live")

    await paper.upsert(Position(asset_class="kr_stock", symbol="005930", quantity=100, avg_entry_price=1,
                                trading_mode="paper"))

    assert await live.get_by_symbol("005930") is None
    assert await live.list_all() == []

    # 같은 종목이라도 모드가 다르면 별도 포지션으로 공존할 수 있다
    await live.upsert(Position(asset_class="kr_stock", symbol="005930", quantity=2, avg_entry_price=1,
                               trading_mode="live"))
    assert (await live.get_by_symbol("005930")).quantity == 2
    assert (await paper.get_by_symbol("005930")).quantity == 100


async def test_open_orders_and_pending_polling_are_separated_by_mode(session):
    paper = SqlAlchemyOrderRepository(session, trading_mode="paper")
    live = SqlAlchemyOrderRepository(session, trading_mode="live")
    await paper.add(_order("cid-paper", "paper", status=OrderStatus.ACCEPTED, broker_order_id="P:1"))

    assert await paper.has_open_order("005930") is True
    assert await live.has_open_order("005930") is False
    assert [o.client_order_id for o in await paper.list_pending()] == ["cid-paper"]
    assert await live.list_pending() == []  # 모의 주문번호를 실전 KIS로 조회하지 않는다
    assert await paper.open_buy_quantity("005930") == 10
    assert await live.open_buy_quantity("005930") == 0
    assert [o.client_order_id for o in await live.list_recent()] == []


async def test_has_open_order_never_ignores_old_pending_or_unknown_orders(session):
    """브로커 주문번호 없이 남은 PENDING/UNKNOWN 주문은 실제로 접수됐을 수 있다 — 시간이
    지나도 같은 종목 신규 주문을 막아야 한다 (사람이 확인 후 상태를 정리한다)."""
    repo = SqlAlchemyOrderRepository(session, trading_mode="live")
    an_hour_ago = datetime.utcnow() - timedelta(hours=1)
    await repo.add(_order("cid-old-pending", "live", status=OrderStatus.PENDING, broker_order_id=None,
                          created_at=an_hour_ago))
    assert await repo.has_open_order("005930") is True

    order = await repo.get_by_client_order_id("cid-old-pending")
    order.status = OrderStatus.UNKNOWN
    await repo.update(order)
    assert await repo.has_open_order("005930") is True
    assert await repo.list_pending() == []  # 주문번호가 없으니 체결 폴링 대상은 아니다
    assert await repo.open_buy_quantity("005930") == 10


async def test_closed_kis_orders_release_symbol_and_unknown_is_not_repolled(session):
    """M4: 거부/만료(cancelled)된 주문은 더 이상 종목을 막지 않고 폴링 대상에서도 빠진다.
    브로커에서도 찾지 못한 UNKNOWN 주문은 종목은 계속 막되, 매 주기 다시 조회하지 않는다."""
    repo = SqlAlchemyOrderRepository(session, trading_mode="paper")
    await repo.add(_order("cid-rejected", "paper", status=OrderStatus.REJECTED, broker_order_id="O:1"))
    await repo.add(_order("cid-expired", "paper", status=OrderStatus.CANCELLED, broker_order_id="O:2"))
    assert await repo.has_open_order("005930") is False
    assert await repo.list_pending() == []

    await repo.add(_order("cid-lost", "paper", status=OrderStatus.UNKNOWN, broker_order_id="O:3"))
    assert await repo.has_open_order("005930") is True
    assert await repo.list_pending() == []
