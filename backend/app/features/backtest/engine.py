"""백테스트 시뮬레이션 루프. 봉 목록을 받아 결과를 돌려주며 DB와 네트워크를 쓰지 않는다.

- 판단은 실시간 러너와 같은 strategy/decision.py와 SubmitGuard를 쓴다.
- 주문 반영은 실거래와 같은 OrderExecutionFacade와 RiskGuard를 쓴다.
- 봉이 끝난 뒤 종가로 판단하고 다음 봉 시가에 체결한다. 체결할 때는 그 뒤의 값을 볼 수 없고,
  마지막 봉에서 나온 신호는 체결할 봉이 없으므로 버린다.
"""

from dataclasses import replace
from datetime import datetime

from app.core.exceptions import RiskLimitExceededError
from app.features.backtest.broker import (
    InMemoryOrders,
    InMemoryPositions,
    KillSwitchOff,
    NoTransaction,
    PnlLedger,
    SimulatedBroker,
)
from app.features.backtest.ports import BacktestError, SimulatedTrade, SimulationResult
from app.features.market_data.ports import Bar
from app.features.risk.guard import RiskGuard
from app.features.strategy.decision import Decision, Holding, append_price, decide, may_submit
from app.features.strategy.engine import MarketSnapshot, Signal
from app.features.strategy.models import Strategy
from app.features.strategy.submit_guard import SubmitGuard
from app.features.trading.facade import OrderExecutionFacade

TRADING_MODE = "backtest"  # 로그에서 실제 주문(paper/live)과 구분하기 위한 값. DB에는 남지 않는다.
_EPOCH = datetime(1970, 1, 1)


async def simulate(
    strategy: Strategy, bars: list[Bar], *, initial_cash: float, fee_rate: float
) -> SimulationResult:
    if len(bars) < 2:
        raise BacktestError("이 기간의 시세가 부족해요. 기간을 늘려 주세요.")

    broker = SimulatedBroker(initial_cash, fee_rate)
    positions = InMemoryPositions()
    ledger = PnlLedger()
    facade = OrderExecutionFacade(
        orders=InMemoryOrders(),
        positions=positions,
        risk_guard=RiskGuard(kill_switch=KillSwitchOff(), daily_pnl=ledger),
        broker=broker,
        uow=NoTransaction(),
    )
    guard = SubmitGuard()
    history: list[float] = []
    trades: list[SimulatedTrade] = []
    pending: Decision | None = None
    rejected = 0
    equity = peak = initial_cash
    max_drawdown = 0.0

    for index, bar in enumerate(bars):
        # 1. 앞 봉에서 나온 신호를 이 봉의 시가에 체결한다.
        if pending is not None:
            broker.set_price(bar.open)
            ledger.last = 0.0  # 본전 매도(손익 0)는 파사드가 기록하지 않는다
            try:
                await facade.submit_order(
                    symbol=strategy.symbol,
                    side=pending.signal.value,
                    asset_class=strategy.asset_class,
                    quantity=pending.quantity,
                    client_order_id=f"backtest-{index}",
                    strategy_id=strategy.id,
                    trading_mode=TRADING_MODE,
                    max_position_size=strategy.max_position_size,
                )
            except RiskLimitExceededError:
                rejected += 1  # 투자금 부족, 최소 주문 금액 미만 등 실제로도 거부될 주문
            else:
                _record_fill(trades, pending, bar, fee_rate, ledger.last)
            pending = None

        # 2. 봉이 끝난 시점의 자산과 낙폭
        position = await positions.get_by_symbol(strategy.symbol)
        held = position.quantity if position is not None else 0.0
        equity = broker.cash + held * bar.close
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, (peak - equity) / peak)

        # 3. 종가까지만 보고 판단한다. 체결은 다음 봉에서 한다.
        append_price(history, bar.close)
        holding = Holding(held, position.avg_entry_price) if held > 0 else None
        decision = decide(strategy, MarketSnapshot(strategy.symbol, bar.close, list(history)), holding)
        now = (bar.timestamp - _EPOCH).total_seconds()
        if may_submit(decision, strategy.id, guard, now):
            guard.record(strategy.id, decision.signal, now)
            pending = decision

    closed = [t.pnl for t in trades if t.pnl is not None]
    return SimulationResult(
        candle_count=len(bars),
        final_equity=equity,
        total_return=equity / initial_cash - 1,
        buy_hold_return=_buy_hold_return(strategy, bars, initial_cash, fee_rate),
        max_drawdown=max_drawdown,
        closed_trades=len(closed),
        win_rate=sum(pnl > 0 for pnl in closed) / len(closed) if closed else None,
        rejected_orders=rejected,
        trades=trades,
    )


def _record_fill(trades: list[SimulatedTrade], decision: Decision, bar: Bar, fee_rate: float, pnl: float) -> None:
    fee = decision.quantity * bar.open * fee_rate
    if decision.signal is Signal.BUY:
        trades.append(SimulatedTrade(bar.timestamp, bar.open, decision.quantity, fee))
        return
    trades[-1] = replace(
        trades[-1], exit_at=bar.timestamp, exit_price=bar.open, exit_reason=decision.reason,
        fee=trades[-1].fee + fee, pnl=pnl,
    )


def _buy_hold_return(strategy: Strategy, bars: list[Bar], initial_cash: float, fee_rate: float) -> float:
    """전략과 같은 최대 수량을 처음 체결할 수 있는 시가에 사서 끝까지 들고 있었을 때의 수익률.

    투자금 전부를 사는 것과 비교하면 전략이 쓰는 금액이 달라 비교가 어긋나므로 수량을 맞춘다.
    끝까지 들고 있는 전략 포지션과 똑같이 매도 수수료는 빼지 않는다.
    """
    unit_cost = bars[1].open * (1 + fee_rate)
    quantity = min(strategy.max_position_size, initial_cash / unit_cost)
    return quantity * (bars[-1].close - unit_cost) / initial_cash
