"""백테스트 요청, 실행, 조회를 실제 Postgres와 API 경로로 확인한다 (시세와 큐는 가짜).

실행 조건은 test_trading_mode_db.py와 같다.
"""

import asyncio
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi import Depends, Header
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.deps import get_current_user
from app.core.exceptions import HistoricalPriceError
from app.db.session import get_db
from app.features.account.models import User
from app.features.backtest.repository import SqlAlchemyBacktestRepository
from app.features.backtest.router import get_enqueue
from app.features.backtest.service import execute_backtest
from app.features.market_data.ports import Bar, HistoricalPriceSource
from app.main import app
from tests.db.test_trading_mode_db import DB_URL, _alembic, _ok, _reset_to_initial_schema, _sql

pytestmark = pytest.mark.skipif(not DB_URL, reason="QUANTPILOT_TEST_DATABASE_URL not set (needs a throwaway Postgres)")

T0 = datetime(2026, 1, 1)
STRATEGY = {
    "name": "비트코인 저가 매수", "asset_class": "crypto", "symbol": "KRW-BTC",
    "entry_rule": {"type": "price_threshold", "below": 10_000},
    "exit_rule": {"type": "price_threshold", "above": 12_000},
    "max_position_size": 2, "stop_loss_pct": 0.1,
}
REQUEST = {"strategy_id": 1, "interval": "1h", "start": "2026-01-01", "end": "2026-01-02",
           "initial_cash": 100_000, "fee_rate": 0.0005}


class FakePrices(HistoricalPriceSource):
    def __init__(self, closes=(11_000, 9_900, 10_000, 12_500, 12_400), error: Exception | None = None) -> None:
        self.closes, self.error, self.requests = closes, error, []

    async def get_candles(self, asset_class, symbol, interval, start, end) -> list[Bar]:
        self.requests.append((asset_class, symbol, interval, start, end))
        if self.error:
            raise self.error
        return [Bar(T0 + timedelta(hours=i), c, c, c, c, 1) for i, c in enumerate(self.closes)]


class World:
    def __init__(self, engine, client: httpx.AsyncClient) -> None:
        self.engine, self.client = engine, client
        self.queue: list[int] = []
        self.queue_down = False

    def enqueue(self, run_id: int) -> None:
        if self.queue_down:
            raise ConnectionError("redis down")
        self.queue.append(run_id)

    async def post(self, user: int = 1, **overrides) -> httpx.Response:
        return await self.client.post("/api/v1/backtests", json=REQUEST | overrides, headers={"x-user": str(user)})

    async def get(self, path: str = "", user: int = 1) -> httpx.Response:
        return await self.client.get(f"/api/v1/backtests{path}", headers={"x-user": str(user)})

    async def work(self, run_id: int, prices: HistoricalPriceSource | None = None) -> None:
        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            await execute_backtest(run_id, SqlAlchemyBacktestRepository(db), prices or FakePrices())


@pytest.fixture
async def world():
    await _reset_to_initial_schema()
    _ok(_alembic("upgrade", "head"))
    engine = create_async_engine(DB_URL)
    async with AsyncSession(engine) as db:
        db.add_all([User(email=f"user{i}@example.com", hashed_password="x") for i in (1, 2)])
        await db.commit()

    async def db_session():
        async with AsyncSession(engine, expire_on_commit=False) as db:
            yield db

    async def user_from_header(x_user: int = Header(), db: AsyncSession = Depends(get_db)) -> User:
        return await db.get(User, x_user)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        world = World(engine, client)
        app.dependency_overrides.update(
            {get_db: db_session, get_current_user: user_from_header, get_enqueue: lambda: world.enqueue}
        )
        created = await client.post("/api/v1/strategies", json=STRATEGY, headers={"x-user": "1"})
        assert created.json()["id"] == 1
        yield world
    app.dependency_overrides.clear()
    await engine.dispose()


async def test_request_run_and_read_result(world):
    response = await world.post()
    assert response.status_code == 202
    body = response.json()
    assert (body["status"], world.queue) == ("queued", [body["id"]])

    prices = FakePrices()
    await world.work(body["id"], prices)
    assert prices.requests == [("crypto", "KRW-BTC", "1h", T0, T0 + timedelta(days=2))]  # 종료일 포함

    result = (await world.get(f"/{body['id']}")).json()
    assert (result["status"], result["error"], result["candle_count"]) == ("completed", None, 5)
    assert (result["closed_trades"], result["win_rate"], result["rejected_orders"]) == (1, 1.0, 0)
    pnl = 2 * (12_400 - 10_000) - 2 * (12_400 + 10_000) * 0.0005
    assert result["total_return"] == pytest.approx(pnl / 100_000)
    assert result["strategy_config"]["name"] == STRATEGY["name"]
    [trade] = result["trades"]
    assert (trade["entry_price"], trade["exit_price"], trade["exit_reason"]) == (10_000, 12_400, "exit_rule")
    assert trade["pnl"] == pytest.approx(pnl)

    [listed] = (await world.get("?strategy_id=1")).json()
    assert listed["id"] == body["id"] and "trades" not in listed


async def test_backtest_leaves_real_orders_and_positions_untouched(world):
    run_id = (await world.post()).json()["id"]
    await world.work(run_id)
    assert await _sql("SELECT (SELECT count(*) FROM orders), (SELECT count(*) FROM positions)") == [(0, 0)]
    assert await _sql("SELECT status FROM strategies") == [("paused",)]


async def test_other_users_cannot_see_the_result(world):
    run_id = (await world.post(user=1)).json()["id"]
    assert (await world.get(f"/{run_id}", user=2)).status_code == 404
    assert (await world.get(user=2)).json() == []


async def test_result_keeps_the_settings_used_even_if_strategy_changes(world):
    run_id = (await world.post()).json()["id"]
    changed = STRATEGY | {"entry_rule": {"type": "price_threshold", "below": 1}}
    await world.client.put("/api/v1/strategies/1", json=changed, headers={"x-user": "1"})
    await world.work(run_id)
    result = (await world.get(f"/{run_id}")).json()
    assert result["closed_trades"] == 1
    assert result["strategy_config"]["entry_rule"]["below"] == 10_000


async def test_simultaneous_requests_start_only_one(world):
    responses = await asyncio.gather(*(world.post(user=1 + i % 2) for i in range(6)))
    assert sorted(r.status_code for r in responses) == [202, 409, 409, 409, 409, 409]
    assert len(world.queue) == 1

    await world.work(world.queue[0])
    assert (await world.post()).status_code == 202  # 끝나면 다시 요청할 수 있다


async def test_duplicate_delivery_runs_once(world):
    run_id = (await world.post()).json()["id"]
    prices = FakePrices()
    await asyncio.gather(*(world.work(run_id, prices) for _ in range(4)))
    assert len(prices.requests) == 1
    assert await _sql("SELECT count(*) FROM backtest_trades") == [(1,)]


@pytest.mark.parametrize(
    "prices, message",
    [
        (FakePrices(error=HistoricalPriceError("업비트에 연결하지 못했어요.")), "업비트에 연결하지 못했어요."),
        (FakePrices(closes=()), "시세가 부족"),
        (FakePrices(error=RuntimeError("password=secret")), "오류가 나서"),
        (FakePrices(error=TimeoutError()), "너무 오래"),
    ],
    ids=["price-source", "no-candles", "unexpected", "timeout"],
)
async def test_failure_is_recorded_with_a_readable_reason(world, prices, message):
    run_id = (await world.post()).json()["id"]
    await world.work(run_id, prices)
    result = (await world.get(f"/{run_id}")).json()
    assert result["status"] == "failed"
    assert message in result["error"] and "secret" not in result["error"]
    assert (await world.post()).status_code == 202  # 실패가 다음 실행을 막지 않는다


async def test_queue_failure_is_reported_and_does_not_block_the_next_request(world):
    world.queue_down = True
    assert (await world.post()).status_code == 503
    assert [r["status"] for r in (await world.get()).json()] == ["failed"]
    world.queue_down = False
    assert (await world.post()).status_code == 202


@pytest.mark.parametrize(
    "age", ["created_at = created_at - interval '6 minutes'",
            "status = 'running', started_at = created_at - interval '11 minutes'"],
    ids=["worker-not-running", "worker-died"],
)
async def test_stuck_run_becomes_failed_and_late_worker_cannot_overwrite_it(world, age):
    run_id = (await world.post()).json()["id"]
    await _sql(f"UPDATE backtest_runs SET {age} WHERE id = {run_id}")
    assert (await world.get(f"/{run_id}")).json()["status"] == "failed"
    await world.work(run_id)
    assert (await world.get(f"/{run_id}")).json()["status"] == "failed"
    assert await _sql("SELECT count(*) FROM backtest_trades") == [(0,)]


async def test_request_validation(world):
    for overrides, status in [
        ({"strategy_id": 99}, 404),
        ({"start": "2026-01-03"}, 422),  # 시작이 종료보다 늦음
        ({"start": "2025-01-01"}, 422),  # 1시간 봉 상한 366일을 하루 넘김
        ({"end": "2999-01-01"}, 422),
        ({"interval": "1m"}, 422),
        ({"initial_cash": 0}, 422),
        ({"fee_rate": -0.1}, 422),
    ]:
        assert (await world.post(**overrides)).status_code == status, overrides
    assert world.queue == []
    assert (await world.post(start="2025-01-02")).status_code == 202  # 정확히 366일


async def test_strategy_that_cannot_be_tested_is_refused(world):
    for change, message in [
        ({"asset_class": "kr_stock", "symbol": "005930"}, "국내 주식"),
        ({"entry_rule": {"type": "rsi"}}, "지원하지 않는 규칙"),
    ]:
        created = await world.client.post("/api/v1/strategies", json=STRATEGY | change, headers={"x-user": "1"})
        response = await world.post(strategy_id=created.json()["id"])
        assert response.status_code == 422
        assert message in response.json()["detail"]


async def test_login_is_required(world):
    del app.dependency_overrides[get_current_user]
    assert (await world.client.post("/api/v1/backtests", json=REQUEST)).status_code == 401
    assert (await world.client.get("/api/v1/backtests/1")).status_code == 401


async def test_migration_can_be_rolled_back(world):
    _ok(_alembic("downgrade", "c3f1a9d2e7b4"))
    _ok(_alembic("upgrade", "head"))
