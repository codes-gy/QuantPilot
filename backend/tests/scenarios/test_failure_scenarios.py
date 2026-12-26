"""장애 시나리오 테스트 묶음 (기획 항목).

실제 브로커·DB 없이, 운영 중 실제로 일어날 수 있는 장애를 주문 경로 전체(task -> 파사드 -> 저장소)에
걸쳐 재현한다. 정리 문서: docs/troubleshooting/failure-scenarios.md

1. 네트워크 오류: 주문 전송/체결 조회 중 연결 실패·타임아웃
2. 워커 재시작: 주문 기록 후 브로커 호출 전에 죽음, 폴링 락을 쥔 채 죽음, 러너 재시작
3. 체결 폴링 중복: 폴링 두 개가 겹쳐 같은 체결을 두 번 반영

실제 Postgres/Redis가 필요한 변형은 tests/db/test_fill_polling_race_db.py,
tests/features/test_poll_single_flight.py(QUANTPILOT_TEST_REDIS_URL)에 있다.
"""

import asyncio
import contextlib

import httpx
import pytest

from app.core.exceptions import BrokerAPIError, BrokerOrderStateUnknownError
from app.features.broker.base import AssetClass, Balance, BrokerAdapter, OrderRequest, OrderResult
from app.features.risk.guard import RiskGuard
from app.features.strategy import runner
from app.features.strategy.submit_guard import SubmitGuard
from app.features.trading import tasks
from app.features.trading.facade import OrderExecutionFacade
from app.features.trading.models import Order, OrderStatus
from tests.features.test_order_execution_facade import InMemoryOrderRepository, InMemoryPositionRepository, InMemoryUnitOfWork
from tests.features.test_poll_single_flight import FakeRedis


class ScriptedBroker(BrokerAdapter):
    """place_order/get_order_fill_status가 미리 정한 순서대로 결과를 내거나 예외를 던진다."""

    asset_class = AssetClass.KR_STOCK

    def __init__(self, place=(), fills=None) -> None:
        self.place_script = list(place)
        self.fill_script = fills or {}
        self.place_calls = 0

    async def place_order(self, order: OrderRequest) -> OrderResult:
        self.place_calls += 1
        outcome = self.place_script.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def cancel_order(self, broker_order_id: str) -> OrderResult:
        raise AssertionError

    async def get_balance(self) -> Balance:
        raise AssertionError

    async def get_order_fill_status(self, broker_order_id: str, ordered_at=None) -> OrderResult:
        outcome = self.fill_script[broker_order_id].pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _accepted(order_id: str) -> OrderResult:
    return OrderResult(broker_order_id=order_id, status="accepted")


def _filled(order_id: str, qty: float = 10, price: float = 70_000) -> OrderResult:
    return OrderResult(broker_order_id=order_id, status="filled", filled_quantity=qty, avg_fill_price=price)


@pytest.fixture
def world(kill_switch):
    orders, positions = InMemoryOrderRepository(), InMemoryPositionRepository()

    def facade(broker: BrokerAdapter) -> OrderExecutionFacade:
        return OrderExecutionFacade(uow=InMemoryUnitOfWork(), 
            orders=orders, positions=positions, risk_guard=RiskGuard(kill_switch=kill_switch), broker=broker
        )

    return orders, positions, facade


@pytest.fixture
def poll_task(monkeypatch, world, kill_switch):
    """tasks._poll_pending_order_fills를 DB·Redis 대신 인메모리 저장소와 가짜 브로커로 돌린다."""
    orders, positions, _ = world
    brokers: dict[str, BrokerAdapter] = {}

    @contextlib.asynccontextmanager
    async def fake_session():
        class _Db:
            async def rollback(self) -> None:
                pass

        yield _Db()

    monkeypatch.setattr(tasks, "AsyncSessionLocal", fake_session)
    monkeypatch.setattr(tasks, "SqlAlchemyOrderRepository", lambda db, mode: orders)
    monkeypatch.setattr(tasks, "SqlAlchemyPositionRepository", lambda db, mode: positions)
    monkeypatch.setattr(tasks, "SqlAlchemyTradingUnitOfWork", lambda db: InMemoryUnitOfWork())
    monkeypatch.setattr(tasks, "SqlAlchemyKillSwitchAuditLogRepository", lambda db: None)
    monkeypatch.setattr(tasks, "RedisKillSwitchRepository", lambda: kill_switch)
    monkeypatch.setattr(tasks, "RedisDailyPnlRepository", lambda mode: None)
    monkeypatch.setattr(tasks, "get_notification_service", lambda: None)
    monkeypatch.setattr(tasks, "get_broker_adapter", lambda asset_class: brokers[asset_class.value])
    return brokers


async def _accepted_order(facade, cid: str, symbol: str, broker_order_id: str, asset_class="kr_stock") -> Order:
    return await facade(ScriptedBroker(place=[_accepted(broker_order_id)])).submit_order(
        symbol=symbol, side="buy", asset_class=asset_class, quantity=10, max_position_size=100, client_order_id=cid
    )


# --- 1. 네트워크 오류 ---


async def test_connection_failure_on_submit_is_rejected_and_next_signal_can_retry(world):
    orders, _, facade = world
    broker = ScriptedBroker(place=[BrokerAPIError("connect failed"), _filled("B-2")])

    with pytest.raises(BrokerAPIError):
        await facade(broker).submit_order(
            symbol="005930", side="buy", asset_class="kr_stock", quantity=10, max_position_size=100,
            client_order_id="sig-1",
        )
    assert (await orders.get_by_client_order_id("sig-1")).status == OrderStatus.REJECTED
    assert await orders.open_buy_quantity("005930") == 0  # 거부된 주문은 한도·종목을 잡고 있지 않다

    # 같은 신호(같은 키)는 다시 보내지 않고, 다음 신호(새 키)만 나간다
    await facade(broker).submit_order(
        symbol="005930", side="buy", asset_class="kr_stock", quantity=10, max_position_size=100,
        client_order_id="sig-1",
    )
    assert broker.place_calls == 1
    await facade(broker).submit_order(
        symbol="005930", side="buy", asset_class="kr_stock", quantity=10, max_position_size=100,
        client_order_id="sig-2",
    )
    assert broker.place_calls == 2


async def test_timeout_after_send_blocks_symbol_until_a_human_resolves_it(world):
    orders, _, facade = world
    broker = ScriptedBroker(place=[BrokerOrderStateUnknownError("read timeout")])
    with pytest.raises(BrokerOrderStateUnknownError):
        await facade(broker).submit_order(
            symbol="005930", side="buy", asset_class="kr_stock", quantity=10, max_position_size=100,
            client_order_id="sig-timeout",
        )
    order = await orders.get_by_client_order_id("sig-timeout")
    assert order.status == OrderStatus.UNKNOWN
    # 접수됐을 수도 있는 수량은 한도 계산에 계속 포함된다 (중복 매수 방지)
    assert await orders.open_buy_quantity("005930") == 10


async def test_network_error_while_polling_one_order_does_not_stop_the_others(world, poll_task):
    """수정 전: httpx.ConnectError처럼 BrokerAPIError가 아닌 예외가 나면 그 주기의 나머지 주문을
    하나도 확인하지 못하고 task 전체가 실패했다."""
    orders, positions, facade = world
    await _accepted_order(facade, "cid-a", "005930", "A-1")
    await _accepted_order(facade, "cid-b", "000660", "B-1")
    poll_task["kr_stock"] = ScriptedBroker(fills={
        "A-1": [httpx.ConnectError("connection reset"), _filled("A-1")],
        "B-1": [_filled("B-1"), _filled("B-1")],
    })

    assert await tasks._poll_pending_order_fills() == 2
    assert (await orders.get_by_client_order_id("cid-a")).status == OrderStatus.ACCEPTED
    assert (await positions.get_by_symbol("000660")).quantity == 10

    # 네트워크가 돌아온 다음 주기에 남은 주문을 확정한다
    assert await tasks._poll_pending_order_fills() == 1
    assert (await positions.get_by_symbol("005930")).quantity == 10


# --- 2. 워커 재시작 ---


async def test_worker_died_between_recording_and_sending_is_never_resent(world):
    """주문을 PENDING으로 기록한 뒤 브로커 응답 전에 워커가 죽으면, 실제로는 접수됐을 수 있다.
    Celery가 같은 task를 다시 실행해도(같은 client_order_id) 재전송하지 않는다."""
    orders, _, facade = world
    await orders.add(Order(
        client_order_id="sig-crash", asset_class="kr_stock", symbol="005930", side="buy", order_type="market",
        quantity=10, status=OrderStatus.PENDING, filled_quantity=0.0, trading_mode="paper",
    ))
    broker = ScriptedBroker(place=[_filled("never")])

    order = await facade(broker).submit_order(
        symbol="005930", side="buy", asset_class="kr_stock", quantity=10, max_position_size=100,
        client_order_id="sig-crash",
    )
    assert broker.place_calls == 0
    assert order.status == OrderStatus.PENDING
    assert await orders.list_pending() == []  # 주문번호가 없으니 폴링도 못 한다 -> 사람이 확인


async def test_poll_lock_left_by_a_dead_worker_expires(monkeypatch):
    """락을 쥔 워커가 죽으면 TTL이 지난 뒤 다음 폴링이 다시 돈다 (영원히 막히지 않는다)."""
    redis = FakeRedis()
    monkeypatch.setattr(tasks, "get_redis", lambda: redis)
    ran = 0

    async def poll() -> int:
        nonlocal ran
        ran += 1
        return 1

    monkeypatch.setattr(tasks, "_poll_pending_order_fills", poll)
    redis.store[tasks._poll_lock_key()] = "dead-worker-token"  # 죽은 워커의 락

    assert await tasks._poll_pending_order_fills_single_flight() == 0
    del redis.store[tasks._poll_lock_key()]  # TTL(_POLL_LOCK_TTL_SECONDS) 만료
    assert await tasks._poll_pending_order_fills_single_flight() == 1
    assert ran == 1


async def test_runner_restart_loses_cooldowns_but_open_order_still_blocks(monkeypatch, kill_switch):
    """러너가 재시작되면 메모리의 쿨다운은 사라진다. 그 사이 미체결 주문이 있으면 DB 기준
    has_open_order가 같은 종목 재주문을 막는다."""
    submitted: list[dict] = []

    class Task:
        @staticmethod
        def delay(**kwargs):
            submitted.append(kwargs)

    async def no_position(symbol):
        return None

    async def open_order(symbol):
        return True

    monkeypatch.setattr(runner, "_current_position_qty_and_entry", no_position)
    monkeypatch.setattr(runner, "_has_open_order", open_order)
    monkeypatch.setattr(runner, "submit_order_task", Task)
    monkeypatch.setattr(runner, "_submit_guard", SubmitGuard())  # 재시작 직후: 빈 상태

    from tests.features.test_strategy_runner import _strategy, _tick

    await runner._evaluate_strategy(_strategy(), _tick(90), RiskGuard(kill_switch=kill_switch))
    assert submitted == []


# --- 3. 체결 폴링 중복 ---


async def test_two_poll_tasks_overlapping_apply_each_fill_once(world, poll_task):
    """폴링 두 개가 동시에 같은 미체결 목록을 읽고 둘 다 체결을 확인해도 포지션에는 한 번만 반영된다."""
    orders, positions, facade = world
    await _accepted_order(facade, "cid-dup", "005930", "D-1")

    gate = asyncio.Barrier(2)

    class BarrierBroker(ScriptedBroker):
        async def get_order_fill_status(self, broker_order_id, ordered_at=None):
            await gate.wait()  # 두 폴링이 모두 주문을 읽은 뒤에야 응답
            return _filled(broker_order_id)

    poll_task["kr_stock"] = BarrierBroker()

    # 두 폴링이 같은 행을 각자 읽은 것처럼, 목록 조회마다 별개의 객체를 돌려준다.
    from tests.features.test_order_execution_facade import _detached_copy

    original_list_pending = orders.list_pending

    async def list_pending_detached():
        return [_detached_copy(o) for o in await original_list_pending()]

    orders.list_pending = list_pending_detached

    await asyncio.wait_for(
        asyncio.gather(tasks._poll_pending_order_fills(), tasks._poll_pending_order_fills()), 5
    )
    assert (await positions.get_by_symbol("005930")).quantity == 10
    assert (await orders.get_by_client_order_id("cid-dup")).status == OrderStatus.FILLED
