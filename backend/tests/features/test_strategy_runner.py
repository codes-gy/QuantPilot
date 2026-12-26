"""전략 러너의 핵심 판단(_evaluate_strategy) 단위 테스트 (M8).

DB·Redis·Celery 없이 돌리기 위해 러너가 쓰는 조회 함수와 submit_order_task.delay를 가짜로 바꾼다.
검증 대상: 손절 우선, 청산·진입 순서, 쿨다운과 재진입 대기, 미체결 주문 확인, 매도 수량.
"""

import pytest

from app.features.risk.guard import RiskGuard
from app.features.strategy import runner
from app.features.strategy.engine import MarketSnapshot
from app.features.strategy.models import Strategy
from app.features.strategy.submit_guard import BUY_COOLDOWN_SECONDS, SELL_COOLDOWN_SECONDS, SubmitGuard

BUY_BELOW_100 = {"type": "price_threshold", "below": 100}
SELL_ABOVE_200 = {"type": "price_threshold", "above": 200}


class FakeTask:
    def __init__(self) -> None:
        self.submitted: list[dict] = []

    def delay(self, **kwargs) -> None:
        self.submitted.append(kwargs)


class World:
    """러너가 보는 외부 상태: 포지션, 미체결 주문 여부, 시계."""

    def __init__(self, monkeypatch) -> None:
        self.position: tuple[float, float] | None = None
        self.open_order = False
        self.now = 1_000.0
        self.open_order_checks = 0
        self.task = FakeTask()

        async def position_of(strategy):
            return self.position

        async def has_open_order(symbol):
            self.open_order_checks += 1
            return self.open_order

        monkeypatch.setattr(runner, "_current_position_qty_and_entry", position_of)
        monkeypatch.setattr(runner, "_has_open_order", has_open_order)
        monkeypatch.setattr(runner, "submit_order_task", self.task)
        monkeypatch.setattr(runner, "_submit_guard", SubmitGuard())
        monkeypatch.setattr(runner.time, "monotonic", lambda: self.now)

    @property
    def sides(self) -> list[str]:
        return [o["side"] for o in self.task.submitted]


@pytest.fixture
def world(monkeypatch) -> World:
    return World(monkeypatch)


@pytest.fixture
def guard(kill_switch) -> RiskGuard:
    return RiskGuard(kill_switch=kill_switch)


def _strategy(**overrides) -> Strategy:
    fields = dict(
        id=7, name="s", asset_class="kr_stock", symbol="005930", status="active",
        entry_rule=BUY_BELOW_100, exit_rule=SELL_ABOVE_200, max_position_size=5, stop_loss_pct=0.1,
    )
    fields.update(overrides)
    return Strategy(**fields)


def _tick(price: float) -> MarketSnapshot:
    return MarketSnapshot(symbol="005930", price=price, price_history=[price])


async def test_entry_without_position_buys_max_position_size(world, guard):
    await runner._evaluate_strategy(_strategy(), _tick(90), guard)
    assert world.task.submitted == [
        {
            "client_order_id": world.task.submitted[0]["client_order_id"],
            "symbol": "005930", "side": "buy", "quantity": 5, "asset_class": "kr_stock", "strategy_id": 7,
        }
    ]


async def test_no_signal_submits_nothing_and_skips_open_order_lookup(world, guard):
    await runner._evaluate_strategy(_strategy(), _tick(150), guard)
    assert world.task.submitted == []
    assert world.open_order_checks == 0


async def test_existing_position_is_not_added_to_even_if_entry_is_true(world, guard):
    """피라미딩 미지원: 포지션이 있으면 매수 조건이 참이어도 사지 않는다."""
    world.position = (3, 95)
    await runner._evaluate_strategy(_strategy(), _tick(90), guard)
    assert world.task.submitted == []


async def test_stop_loss_sells_whole_position_even_without_exit_rule(world, guard):
    world.position = (3, 100)
    await runner._evaluate_strategy(_strategy(exit_rule={}), _tick(89), guard)  # -11% <= -10%
    assert world.sides == ["sell"]
    assert world.task.submitted[0]["quantity"] == 3


async def test_stop_loss_wins_over_entry_signal(world, guard):
    """손절가가 매수 조건 가격대와 겹쳐도 매수가 아니라 매도가 나가야 한다."""
    world.position = (3, 100)
    await runner._evaluate_strategy(_strategy(), _tick(80), guard)  # 80 < 100: 매수 조건도 참
    assert world.sides == ["sell"]


async def test_exit_rule_sells_whole_position(world, guard):
    world.position = (4, 150)
    await runner._evaluate_strategy(_strategy(), _tick(210), guard)
    assert world.sides == ["sell"]
    assert world.task.submitted[0]["quantity"] == 4


async def test_holding_without_stop_loss_or_exit_does_nothing(world, guard):
    world.position = (4, 150)
    await runner._evaluate_strategy(_strategy(), _tick(140), guard)  # -6.7%, 손절 10%
    assert world.task.submitted == []


async def test_open_order_blocks_new_submission(world, guard):
    world.open_order = True
    await runner._evaluate_strategy(_strategy(), _tick(90), guard)
    assert world.task.submitted == []


async def test_open_order_also_blocks_stop_loss_resubmission(world, guard):
    """이미 매도 주문이 미체결이면 손절 신호가 와도 같은 수량을 또 팔지 않는다."""
    world.position, world.open_order = (3, 100), True
    await runner._evaluate_strategy(_strategy(), _tick(80), guard)
    assert world.task.submitted == []


async def test_buy_cooldown_blocks_repeat_buys_until_it_expires(world, guard):
    await runner._evaluate_strategy(_strategy(), _tick(90), guard)
    world.now += BUY_COOLDOWN_SECONDS - 1
    await runner._evaluate_strategy(_strategy(), _tick(90), guard)  # 워커가 아직 주문을 기록 못 한 사이
    assert world.sides == ["buy"]

    world.now += 1
    await runner._evaluate_strategy(_strategy(), _tick(90), guard)
    assert world.sides == ["buy", "buy"]


async def test_buy_cooldown_does_not_delay_stop_loss(world, guard):
    await runner._evaluate_strategy(_strategy(), _tick(90), guard)
    world.position = (5, 90)
    world.now += 1  # 매수 직후 급락
    await runner._evaluate_strategy(_strategy(), _tick(80), guard)
    assert world.sides == ["buy", "sell"]


async def test_no_rebuy_after_stop_loss_until_entry_condition_resets(world, guard):
    world.position = (3, 100)
    await runner._evaluate_strategy(_strategy(), _tick(80), guard)  # 손절
    world.position = None
    world.now += BUY_COOLDOWN_SECONDS * 10
    await runner._evaluate_strategy(_strategy(), _tick(80), guard)  # 가격은 여전히 매수 조건 안
    assert world.sides == ["sell"]

    await runner._evaluate_strategy(_strategy(), _tick(120), guard)  # 매수 조건이 한 번 거짓
    await runner._evaluate_strategy(_strategy(), _tick(90), guard)
    assert world.sides == ["sell", "buy"]


def test_runner_refuses_to_trade_a_symbol_watched_by_two_active_strategies():
    """M6: 활성화 검사 이전에 만들어졌거나 동시에 켜져서 같은 종목 활성 전략이 둘 이상이면,
    어느 쪽이 포지션 주인인지 알 수 없으므로 그 종목은 아예 평가하지 않는다."""
    a = _strategy(id=1, symbol="005930")
    b = _strategy(id=2, symbol="005930")
    c = _strategy(id=3, symbol="000660")
    crypto = _strategy(id=4, asset_class="crypto", symbol="KRW-BTC")

    grouped = runner._strategies_by_symbol([a, b, c, crypto], runner.AssetClass.KR_STOCK)

    assert grouped == {"000660": c}


async def test_stop_loss_is_submitted_again_when_the_queued_sell_never_ran(world, guard):
    """큐에서 만료된 매도는 주문 행도 포지션 변화도 남기지 않는다. 가격이 여전히 손절선 아래면
    매도 쿨다운이 지난 다음 틱에 새 키로 다시 나가야 한다."""
    world.position = (3, 100)
    await runner._evaluate_strategy(_strategy(), _tick(80), guard)
    world.now += SELL_COOLDOWN_SECONDS - 1
    await runner._evaluate_strategy(_strategy(), _tick(80), guard)
    assert world.sides == ["sell"]

    world.now += 1
    await runner._evaluate_strategy(_strategy(), _tick(80), guard)
    assert world.sides == ["sell", "sell"]
    first, second = (o["client_order_id"] for o in world.task.submitted)
    assert first != second
