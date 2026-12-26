"""백테스트 엔진: 고정된 봉으로 체결 시점, 손익, 지표가 정확한지 확인한다. 네트워크와 DB를 쓰지 않는다."""

import dataclasses
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app.features.backtest.engine import simulate
from app.features.backtest.ports import BacktestError
from app.features.broker.kis.client import KISBrokerAdapter
from app.features.broker.upbit.client import UpbitBrokerAdapter
from app.features.broker.upbit.paper import UpbitPaperBrokerAdapter
from app.features.market_data.ports import Bar
from app.features.risk.guard import RiskGuard
from app.features.strategy import runner
from app.features.strategy.engine import MarketSnapshot
from app.features.strategy.models import Strategy
from app.features.strategy.submit_guard import SubmitGuard

T0 = datetime(2026, 1, 1)
# 익절, 손절, 재진입 대기, 익절이 차례로 나오는 종가
CLOSES = [11_000, 9_900, 10_500, 12_500, 11_000, 9_800, 9_700, 8_500, 10_500, 9_700, 9_600, 12_100, 11_900, 11_900]
BACKEND_DIR = Path(__file__).resolve().parents[2]


def _bars(*open_close: tuple[float, float]) -> list[Bar]:
    return [
        Bar(T0 + timedelta(hours=i), o, max(o, c) + 1, min(o, c) - 1, c, 1.0) for i, (o, c) in enumerate(open_close)
    ]


def _strategy(**overrides) -> Strategy:
    fields = dict(
        id=1, name="s", asset_class="crypto", symbol="KRW-BTC", status="paused",
        entry_rule={"type": "price_threshold", "below": 10_000},
        exit_rule={"type": "price_threshold", "above": 12_000},
        max_position_size=2, stop_loss_pct=0.1,
    )
    fields.update(overrides)
    return Strategy(**fields)


async def _run(bars, strategy=None, cash=100_000, fee=0.0):
    return await simulate(strategy or _strategy(), bars, initial_cash=cash, fee_rate=fee)


def _hour(i: int) -> datetime:
    return T0 + timedelta(hours=i)


async def test_threshold_entry_and_exit_fill_at_next_open_with_fees():
    bars = _bars((11_000, 11_000), (10_500, 9_900), (9_800, 11_000), (11_500, 12_500), (12_600, 12_400))

    result = await _run(bars, fee=0.01)

    [trade] = result.trades
    assert (trade.entry_at, trade.entry_price) == (_hour(2), 9_800)  # 신호는 1번 봉 종가 9,900
    assert (trade.exit_at, trade.exit_price, trade.exit_reason) == (_hour(4), 12_600, "exit_rule")
    assert trade.quantity == 2
    assert trade.fee == pytest.approx(2 * (9_800 + 12_600) * 0.01)
    assert trade.pnl == pytest.approx(2 * (12_600 - 9_800) - trade.fee)
    assert result.final_equity == pytest.approx(100_000 + trade.pnl)
    assert result.total_return == pytest.approx(trade.pnl / 100_000)
    assert (result.closed_trades, result.win_rate, result.rejected_orders) == (1, 1.0, 0)


async def test_stop_loss_then_no_rebuy_until_entry_condition_resets():
    bars = _bars(
        (11_000, 9_900), (10_000, 8_900), (8_800, 8_700), (8_700, 8_600),  # 매수, 손절, 조건은 계속 참
        (8_600, 11_000), (11_000, 9_500), (9_400, 9_600),  # 조건이 풀렸다가 다시 참
    )
    result = await _run(bars)

    assert [(t.entry_at, t.exit_reason) for t in result.trades] == [(_hour(1), "stop_loss"), (_hour(6), None)]
    assert result.trades[0].pnl == pytest.approx(2 * (8_800 - 10_000))
    assert (result.closed_trades, result.win_rate) == (1, 0.0)
    assert result.trades[1].pnl is None  # 끝까지 들고 있는 포지션
    assert result.final_equity == pytest.approx(100_000 - 2_400 + 2 * (9_600 - 9_400))


async def test_break_even_sale_does_not_reuse_the_previous_profit():
    """파사드는 실현손익이 0이면 기록하지 않는다. 직전 거래의 손익이 따라오면 안 된다."""
    bars = _bars(
        (9_000, 9_900), (9_900, 12_500), (12_500, 11_000), (11_000, 9_900), (9_900, 12_500), (9_900, 9_900)
    )
    assert [t.pnl for t in (await _run(bars)).trades] == [5_200, 0]


async def test_moving_average_cross_entry():
    strategy = _strategy(entry_rule={"type": "ma_cross", "fast": 1, "slow": 3}, exit_rule={}, stop_loss_pct=0.5)
    bars = _bars((9_000, 9_000), (9_000, 8_900), (8_900, 9_500), (9_600, 9_700))
    result = await _run(bars, strategy)
    assert [(t.entry_at, t.entry_price) for t in result.trades] == [(_hour(3), 9_600)]


async def test_signal_on_last_bar_is_not_filled():
    result = await _run(_bars((11_000, 11_000), (11_000, 9_000)))
    assert result.trades == []
    assert result.final_equity == 100_000


async def test_past_trades_do_not_change_when_the_future_changes():
    """미래 데이터를 보지 않는다는 증명: 체결 시각 뒤의 값을 바꿔도 그때까지의 체결은 같다.

    cut번 봉은 시가만 남기고 나머지 값과 그 뒤 봉을 모두 바꾼다. cut번 봉 시가에 체결된 것까지 같아야 한다.
    """
    bars = _bars(*[(c + 37 * (i % 3), c) for i, c in enumerate(CLOSES)])
    full = await _run(bars)
    assert full.closed_trades >= 3

    def fills(result, until: datetime):
        events = []
        for t in result.trades:
            events += [("buy", t.entry_at, t.entry_price)]
            events += [("sell", t.exit_at, t.exit_price, t.pnl)] if t.exit_at else []
        return [e for e in events if e[1] <= until]

    for cut in range(1, len(bars)):
        expected = fills(full, _hour(cut))
        for close in (1.0, 9_999.0, 99_999.0):
            changed = [dataclasses.replace(bars[cut], high=close, low=close, close=close)] + [
                dataclasses.replace(b, open=close, high=close, low=close, close=close) for b in bars[cut + 1 :]
            ]
            assert fills(await _run(bars[:cut] + changed), _hour(cut)) == expected
        assert fills(await _run(bars[: cut + 1]), _hour(cut)) == expected


async def test_fill_ignores_everything_but_the_open_of_the_fill_bar():
    base = _bars((11_000, 9_900), (9_800, 9_850), (9_900, 12_500), (12_600, 12_600))
    moved = [
        base[0], dataclasses.replace(base[1], high=99_999, low=1, close=9_999),
        base[2], dataclasses.replace(base[3], high=99_999, low=1, close=20_000),
    ]
    for bars in (base, moved):
        [trade] = (await _run(bars)).trades
        assert (trade.entry_price, trade.exit_price, trade.pnl) == (9_800, 12_600, 5_600)


async def test_max_drawdown_is_the_largest_fall_from_a_peak():
    strategy = _strategy(exit_rule={}, stop_loss_pct=0.9, max_position_size=10)
    # 10,000에 10개 매수 후 자산: 100,000 -> 120,000 -> 60,000 -> 90,000
    result = await _run(_bars((9_000, 9_000), (10_000, 10_000), (0, 12_000), (0, 6_000), (0, 9_000)), strategy)
    assert result.max_drawdown == pytest.approx(0.5)
    assert result.total_return == pytest.approx(-0.1)


async def test_buy_and_hold_uses_same_quantity_from_first_tradable_open():
    result = await _run(_bars((11_000, 11_000), (12_000, 13_000), (13_000, 15_000)), fee=0.01)
    assert result.trades == []
    assert result.buy_hold_return == pytest.approx((2 * 15_000 - 2 * 12_000 * 1.01) / 100_000)


async def test_buy_and_hold_never_spends_more_than_the_cash():
    result = await _run(_bars((20_000, 20_000), (20_000, 20_000), (20_000, 30_000)), cash=10_000)
    assert result.buy_hold_return == pytest.approx(0.5)


@pytest.mark.parametrize("quantity, cash", [(2, 15_000), (0.1, 100_000)], ids=["not-enough-cash", "below-minimum"])
async def test_orders_the_exchange_would_refuse_are_counted_not_filled(quantity, cash):
    result = await _run(_bars((9_000, 9_000), (9_000, 9_000), (9_000, 9_000)), _strategy(max_position_size=quantity), cash)
    assert result.trades == []
    assert result.rejected_orders == 2
    assert result.final_equity == cash


@pytest.mark.parametrize("count", [0, 1])
async def test_too_few_bars_is_an_error(count):
    with pytest.raises(BacktestError, match="시세"):
        await _run(_bars((9_000, 9_000), (9_000, 9_000))[:count])


async def test_runner_and_backtest_give_the_same_signals(monkeypatch, kill_switch):
    """같은 시세를 실시간 러너 경로와 백테스트에 흘리면 같은 봉에서 같은 방향의 주문이 나온다."""
    bars = _bars(*[(c, c) for c in CLOSES])
    strategy = _strategy()
    submitted: list[dict] = []
    position: tuple[float, float] | None = None
    clock = 0.0

    class Task:
        def delay(self, **kwargs):
            submitted.append(kwargs)

    async def current_position(symbol):
        return position

    async def no_open_order(symbol):
        return False

    monkeypatch.setattr(runner, "submit_order_task", Task())
    monkeypatch.setattr(runner, "_current_position_qty_and_entry", current_position)
    monkeypatch.setattr(runner, "_has_open_order", no_open_order)
    monkeypatch.setattr(runner, "_submit_guard", SubmitGuard())
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock)

    live, history, pending = [], [], None
    for i, bar in enumerate(bars):
        if pending is not None:
            live.append((pending["side"], bar.timestamp, pending["quantity"]))
            position = (pending["quantity"], bar.open) if pending["side"] == "buy" else None
            pending = None
        clock = i * 3_600.0
        history.append(bar.close)
        before = len(submitted)
        await runner._evaluate_strategy(
            strategy, MarketSnapshot("KRW-BTC", bar.close, list(history)), RiskGuard(kill_switch=kill_switch)
        )
        pending = submitted[-1] if len(submitted) > before else None

    simulated = []
    for t in (await _run(bars)).trades:
        simulated.append(("buy", t.entry_at, t.quantity))
        if t.exit_at:
            simulated.append(("sell", t.exit_at, t.quantity))
    assert len(live) >= 5
    assert simulated == live


# --- 실제 브로커를 부를 수 없다 ---


async def test_simulation_never_touches_real_brokers_or_network(monkeypatch):
    async def forbidden(*args, **kwargs):
        raise AssertionError("backtest must not reach a real broker")

    for adapter in (KISBrokerAdapter, UpbitBrokerAdapter, UpbitPaperBrokerAdapter):
        monkeypatch.setattr(adapter, "place_order", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)

    result = await _run(_bars((9_000, 9_000), (9_000, 12_500), (12_500, 12_500)))
    assert result.closed_trades == 1


def test_backtest_code_does_not_even_import_broker_adapters():
    """백테스트 task가 불러오는 모듈 전체에 주문 어댑터, 브로커 팩토리, 주문 task가 없어야 한다."""
    code = (
        "import sys, app.features.backtest.tasks\n"
        "banned = ('app.features.broker.factory', 'app.features.broker.kis', 'app.features.broker.upbit.client',"
        " 'app.features.broker.upbit.paper', 'app.features.trading.tasks', 'app.features.strategy.runner')\n"
        "print([m for m in sys.modules if m.startswith(banned)])"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=BACKEND_DIR, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "[]"
