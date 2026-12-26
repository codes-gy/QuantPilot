"""시세 하나를 보고 무엇을 할지 정하는 판단 로직. 입출력(DB, Redis, 시계, 주문 제출)이 없다.

실시간 러너(runner.py)와 백테스트(backtest/engine.py)가 이 모듈을 함께 쓴다. 판단을 두 곳에
따로 적으면 백테스트 결과가 실거래와 어긋나므로, 순서나 조건을 바꿀 때는 여기만 고친다.

판단 순서: 손절, exit_rule, (포지션이 없을 때만) entry_rule.
"""

from dataclasses import dataclass

from app.features.risk.guard import stop_loss_violation
from app.features.strategy.engine import MarketSnapshot, Signal, evaluate_entry, evaluate_exit
from app.features.strategy.models import Strategy
from app.features.strategy.submit_guard import SubmitGuard

MAX_PRICE_HISTORY = 200


@dataclass(frozen=True)
class Holding:
    quantity: float
    avg_entry_price: float


@dataclass(frozen=True)
class Decision:
    signal: Signal
    quantity: float = 0.0
    reason: str | None = None  # stop_loss | exit_rule | entry_rule
    detail: str | None = None  # 손절이면 손실률 설명 (로그용)
    entry_signal: Signal | None = None  # 진입 규칙을 평가했을 때만 그 결과 (재진입 대기 해제용)


def append_price(history: list[float], price: float) -> None:
    """최근 MAX_PRICE_HISTORY개만 남기며 가격을 추가한다."""
    history.append(price)
    if len(history) > MAX_PRICE_HISTORY:
        del history[: len(history) - MAX_PRICE_HISTORY]


def decide(strategy: Strategy, snapshot: MarketSnapshot, holding: Holding | None) -> Decision:
    if holding is not None:
        # 1. 손절은 exit_rule과 무관하게 항상 먼저 확인해 강제 청산한다.
        violation = stop_loss_violation(
            strategy.symbol, holding.avg_entry_price, snapshot.price, strategy.stop_loss_pct
        )
        if violation is not None:
            return Decision(Signal.SELL, holding.quantity, "stop_loss", violation)
        # 2. 손절이 아니면 전략의 exit_rule로 일반 청산 신호를 평가한다.
        if strategy.exit_rule and evaluate_exit(strategy.exit_rule, snapshot) is Signal.SELL:
            return Decision(Signal.SELL, holding.quantity, "exit_rule")
        # 포지션이 이미 있는데 추가 매수하는 피라미딩은 아직 지원하지 않는다.
        return Decision(Signal.HOLD)

    # 3. 포지션이 없을 때만 신규 진입(entry_rule)을 평가한다.
    if not strategy.entry_rule:
        return Decision(Signal.HOLD)
    signal = evaluate_entry(strategy.entry_rule, snapshot)
    if signal is Signal.HOLD:
        return Decision(Signal.HOLD, entry_signal=signal)
    # TODO: 지금은 max_position_size 전량을 한 번에 매수하는 단순 사이징이다.
    #       분할 매수/자금 배분 등 정교한 사이징 규칙은 이후 개선 대상.
    # 포지션 한도(보유 수량 + 미체결 매수 + 이번 수량)는 주문 직전 OrderExecutionFacade가 확인한다.
    return Decision(signal, strategy.max_position_size, "entry_rule", entry_signal=signal)


def may_submit(decision: Decision, strategy_id: int, guard: SubmitGuard, now: float) -> bool:
    """쿨다운과 재진입 대기(submit_guard.py)를 적용해, 이 판단을 주문으로 내도 되는지 돌려준다."""
    if decision.entry_signal is not None:
        guard.entry_evaluated(strategy_id, decision.entry_signal)
    return decision.signal is not Signal.HOLD and guard.allows(strategy_id, decision.signal, now)
