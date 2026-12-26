"""러너와 백테스트가 함께 쓰는 판단 함수(strategy/decision.py) 단위 테스트.

러너를 거친 동작은 test_strategy_runner.py가 그대로 확인한다. 여기서는 DB, Redis, 시계 없이
값만 넣어도 같은 판단이 나오는지 본다.
"""

import pytest

from app.features.strategy.decision import MAX_PRICE_HISTORY, Holding, append_price, decide, may_submit
from app.features.strategy.engine import MarketSnapshot, Signal
from app.features.strategy.models import Strategy
from app.features.strategy.submit_guard import SubmitGuard


def _strategy(**overrides) -> Strategy:
    fields = dict(
        id=7, name="s", asset_class="crypto", symbol="KRW-BTC", status="paused",
        entry_rule={"type": "price_threshold", "below": 100},
        exit_rule={"type": "price_threshold", "above": 200},
        max_position_size=5, stop_loss_pct=0.1,
    )
    fields.update(overrides)
    return Strategy(**fields)


def _at(price: float) -> MarketSnapshot:
    return MarketSnapshot(symbol="KRW-BTC", price=price, price_history=[price])


@pytest.mark.parametrize(
    "holding, price, signal, quantity, reason",
    [
        (None, 90, Signal.BUY, 5, "entry_rule"),
        (None, 150, Signal.HOLD, 0, None),
        (Holding(3, 100), 90, Signal.SELL, 3, "stop_loss"),  # 손절 비율과 정확히 같으면 판다
        (Holding(3, 100), 91, Signal.HOLD, 0, None),  # 매수 조건이 참이어도 추가 매수하지 않는다
        (Holding(3, 150), 210, Signal.SELL, 3, "exit_rule"),
    ],
)
def test_decides_stop_loss_then_exit_then_entry(holding, price, signal, quantity, reason):
    decision = decide(_strategy(), _at(price), holding)
    assert (decision.signal, decision.quantity, decision.reason) == (signal, quantity, reason)


def test_stop_loss_works_without_exit_rule():
    assert decide(_strategy(exit_rule={}), _at(80), Holding(3, 100)).reason == "stop_loss"


def test_no_rebuy_after_sell_until_entry_condition_resets():
    strategy, guard = _strategy(), SubmitGuard()
    guard.record(strategy.id, Signal.SELL, 0.0)

    assert not may_submit(decide(strategy, _at(80), None), strategy.id, guard, 1_000.0)
    assert not may_submit(decide(strategy, _at(120), None), strategy.id, guard, 2_000.0)  # 조건이 거짓이 됨
    assert may_submit(decide(strategy, _at(80), None), strategy.id, guard, 3_000.0)


def test_price_history_keeps_only_the_latest_prices():
    history: list[float] = []
    for price in range(MAX_PRICE_HISTORY + 5):
        append_price(history, float(price))
    assert len(history) == MAX_PRICE_HISTORY
    assert (history[0], history[-1]) == (5.0, float(MAX_PRICE_HISTORY + 4))
