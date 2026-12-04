"""positions: trading_mode 칼럼 추가, (trading_mode, symbol) 단위로 유일

Revision ID: c3f1a9d2e7b4
Revises: 85ea531eb367
Create Date: 2026-12-04 00:00:00

기존 positions 행에는 어느 모드의 포지션인지 기록이 없다. 잘못 붙이면 모의 포지션을 근거로
실전 매도가 나가거나 실전 포지션의 손절이 빠질 수 있으므로, 추측하지 않는다:

- positions가 비어 있거나, orders에 live 주문이 한 번도 없으면 기존 행을 'paper'로 붙인다.
- live 주문 기록이 있는데 positions에 행이 있으면 마이그레이션을 거부한다. 운영자가 확인한 뒤
  `alembic -x existing_positions_mode=paper|live upgrade head`로 직접 지정해야 한다.
- 오프라인(--sql) 모드에서는 DB를 조회할 수 없으므로 -x 값을 반드시 지정해야 한다.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

# revision identifiers, used by Alembic.
revision: str = "c3f1a9d2e7b4"
down_revision: Union[str, None] = "85ea531eb367"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_VALID_MODES = ("paper", "live")
_X_ARG = "existing_positions_mode"


def _existing_positions_mode() -> str:
    chosen = context.get_x_argument(as_dictionary=True).get(_X_ARG)
    if chosen is not None:
        if chosen not in _VALID_MODES:
            raise RuntimeError(f"-x {_X_ARG} must be one of {_VALID_MODES}, got {chosen!r}")
        return chosen

    if context.is_offline_mode():
        raise RuntimeError(f"offline(--sql) migration needs explicit -x {_X_ARG}=paper|live")

    bind = op.get_bind()
    position_count = bind.execute(sa.text("SELECT count(*) FROM positions")).scalar_one()
    live_order_count = bind.execute(
        sa.text("SELECT count(*) FROM orders WHERE trading_mode = 'live'")
    ).scalar_one()
    if position_count and live_order_count:
        raise RuntimeError(
            f"positions has {position_count} row(s) and orders has {live_order_count} live order(s): "
            "cannot tell whether existing positions are paper or live. Compare them with the KIS "
            "account balance, then rerun with "
            f"`alembic -x {_X_ARG}=paper upgrade head` or `alembic -x {_X_ARG}=live upgrade head` "
            "(see docs/runbook.md)."
        )
    return "paper"


def upgrade() -> None:
    mode = _existing_positions_mode()

    op.add_column("positions", sa.Column("trading_mode", sa.String(), nullable=True))
    op.execute(sa.text("UPDATE positions SET trading_mode = :mode").bindparams(mode=mode))
    op.alter_column("positions", "trading_mode", nullable=False)

    op.drop_index("ix_positions_symbol", table_name="positions")
    op.create_index("ix_positions_symbol", "positions", ["symbol"], unique=False)
    op.create_index("ix_positions_trading_mode", "positions", ["trading_mode"], unique=False)
    op.create_unique_constraint(
        "uq_positions_trading_mode_symbol", "positions", ["trading_mode", "symbol"]
    )


def downgrade() -> None:
    # 되돌리면 symbol 하나에 포지션 하나만 남을 수 있다. 같은 종목이 두 모드에 다 있으면
    # 어느 쪽을 버릴지 정할 수 없으므로 거부한다.
    if not context.is_offline_mode():
        duplicated = op.get_bind().execute(
            sa.text("SELECT count(*) FROM (SELECT symbol FROM positions GROUP BY symbol HAVING count(*) > 1) d")
        ).scalar_one()
        if duplicated:
            raise RuntimeError(
                f"{duplicated} symbol(s) have both paper and live positions; resolve them before downgrading"
            )

    op.drop_constraint("uq_positions_trading_mode_symbol", "positions", type_="unique")
    op.drop_index("ix_positions_trading_mode", table_name="positions")
    op.drop_index("ix_positions_symbol", table_name="positions")
    op.create_index("ix_positions_symbol", "positions", ["symbol"], unique=True)
    op.drop_column("positions", "trading_mode")
