"""백테스트: 과거 시세 캐시(candles 유일 제약, candle_coverage)와 결과 테이블

Revision ID: e7b2c4d9f1a3
Revises: c3f1a9d2e7b4
Create Date: 2026-12-26 00:00:00

기존 테이블 중 바뀌는 것은 candles의 유일 제약뿐이다. 지금까지 candles에 쓰는 코드가 없어 보통 비어
있다. 직접 넣은 중복 봉이 있으면 제약을 만들지 못하고 실패하며, 어느 행을 지울지는 추측하지 않는다.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e7b2c4d9f1a3"
down_revision: Union[str, None] = "c3f1a9d2e7b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_unique_constraint("uq_candles_bar", "candles", ["asset_class", "symbol", "interval", "timestamp"])
    op.create_table(
        "candle_coverage",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("asset_class", sa.String(), nullable=False),
        sa.Column("symbol", sa.String(), nullable=False),
        sa.Column("interval", sa.String(), nullable=False),
        sa.Column("start_at", sa.DateTime(), nullable=False),
        sa.Column("end_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_candle_coverage_series", "candle_coverage", ["asset_class", "symbol", "interval"])

    op.create_table(
        "backtest_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("strategy_id", sa.Integer(), nullable=False),
        sa.Column("strategy_config", sa.JSON(), nullable=False),
        sa.Column("interval", sa.String(), nullable=False),
        sa.Column("start_at", sa.DateTime(), nullable=False),
        sa.Column("end_at", sa.DateTime(), nullable=False),
        sa.Column("initial_cash", sa.Float(), nullable=False),
        sa.Column("fee_rate", sa.Float(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("candle_count", sa.Integer(), nullable=True),
        sa.Column("final_equity", sa.Float(), nullable=True),
        sa.Column("total_return", sa.Float(), nullable=True),
        sa.Column("buy_hold_return", sa.Float(), nullable=True),
        sa.Column("max_drawdown", sa.Float(), nullable=True),
        sa.Column("closed_trades", sa.Integer(), nullable=True),
        sa.Column("win_rate", sa.Float(), nullable=True),
        sa.Column("rejected_orders", sa.Integer(), nullable=True),
    )
    op.create_index("ix_backtest_runs_user_id", "backtest_runs", ["user_id"])
    op.create_index("ix_backtest_runs_strategy_id", "backtest_runs", ["strategy_id"])
    # 대기/실행 중인 백테스트는 전체에서 하나만
    op.create_index(
        "uq_backtest_runs_one_active", "backtest_runs", [sa.text("(true)")], unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )

    op.create_table(
        "backtest_trades",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("backtest_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("entry_at", sa.DateTime(), nullable=False),
        sa.Column("entry_price", sa.Float(), nullable=False),
        sa.Column("quantity", sa.Float(), nullable=False),
        sa.Column("fee", sa.Float(), nullable=False),
        sa.Column("exit_at", sa.DateTime(), nullable=True),
        sa.Column("exit_price", sa.Float(), nullable=True),
        sa.Column("exit_reason", sa.String(), nullable=True),
        sa.Column("pnl", sa.Float(), nullable=True),
    )
    op.create_index("ix_backtest_trades_run_id", "backtest_trades", ["run_id"])


def downgrade() -> None:
    op.drop_table("backtest_trades")
    op.drop_table("backtest_runs")
    op.drop_table("candle_coverage")
    op.drop_constraint("uq_candles_bar", "candles", type_="unique")
