from datetime import datetime
from enum import StrEnum

from sqlalchemy import JSON, ForeignKey, Index, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class BacktestStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class BacktestRun(Base):
    __tablename__ = "backtest_runs"
    __table_args__ = (
        # 대기/실행 중인 행은 전체에서 하나만 허용한다. 동시에 들어온 요청도 DB가 하나만 받는다.
        Index(
            "uq_backtest_runs_one_active", text("(true)"), unique=True,
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    # 전략을 지워도 결과는 남긴다 (orders.strategy_id와 같은 방식이라 외래키를 두지 않는다).
    strategy_id: Mapped[int] = mapped_column(index=True)
    # 요청할 때의 전략 설정. 나중에 전략을 고쳐도 무엇을 시험한 결과인지 알 수 있다.
    strategy_config: Mapped[dict] = mapped_column(JSON)

    interval: Mapped[str]
    start_at: Mapped[datetime]  # UTC, 포함
    end_at: Mapped[datetime]  # UTC, 제외
    initial_cash: Mapped[float]
    fee_rate: Mapped[float]

    status: Mapped[str] = mapped_column(default=BacktestStatus.QUEUED)
    error: Mapped[str | None]
    created_at: Mapped[datetime]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]

    candle_count: Mapped[int | None]
    final_equity: Mapped[float | None]
    total_return: Mapped[float | None]
    buy_hold_return: Mapped[float | None]
    max_drawdown: Mapped[float | None]
    closed_trades: Mapped[int | None]
    win_rate: Mapped[float | None]
    rejected_orders: Mapped[int | None]


class BacktestTrade(Base):
    __tablename__ = "backtest_trades"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("backtest_runs.id", ondelete="CASCADE"), index=True)
    entry_at: Mapped[datetime]
    entry_price: Mapped[float]
    quantity: Mapped[float]
    fee: Mapped[float]
    exit_at: Mapped[datetime | None]
    exit_price: Mapped[float | None]
    exit_reason: Mapped[str | None]
    pnl: Mapped[float | None]
