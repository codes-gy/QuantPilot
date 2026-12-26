from datetime import date, datetime

from pydantic import BaseModel, Field

from app.features.backtest.models import BacktestStatus
from app.features.market_data.ports import CandleInterval


class BacktestCreate(BaseModel):
    strategy_id: int
    interval: CandleInterval
    # UTC 날짜, 양 끝 포함. 업비트 일봉의 하루가 UTC 0시(한국 시간 오전 9시)에 시작해서 UTC로 받는다.
    start: date
    end: date
    initial_cash: float = Field(gt=0, le=1e12, allow_inf_nan=False)
    fee_rate: float = Field(ge=0, le=0.05, allow_inf_nan=False)  # 0.0005 = 0.05%, 매수와 매도에 각각 적용


class BacktestOut(BaseModel):
    """시각은 모두 UTC이고, 비율은 0.01 = 1%다."""

    id: int
    strategy_id: int
    strategy_config: dict
    interval: CandleInterval
    start_at: datetime
    end_at: datetime
    initial_cash: float
    fee_rate: float
    status: BacktestStatus
    error: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    candle_count: int | None
    final_equity: float | None
    total_return: float | None
    buy_hold_return: float | None
    max_drawdown: float | None
    closed_trades: int | None
    win_rate: float | None
    rejected_orders: int | None

    model_config = {"from_attributes": True}


class BacktestTradeOut(BaseModel):
    entry_at: datetime
    entry_price: float
    quantity: float
    fee: float
    exit_at: datetime | None
    exit_price: float | None
    exit_reason: str | None
    pnl: float | None

    model_config = {"from_attributes": True}


class BacktestDetailOut(BacktestOut):
    trades: list[BacktestTradeOut]
