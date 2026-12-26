"""증권사 잔고와 포지션의 차이 기록 (position_mismatches)

Revision ID: a4d8f0b6c2e5
Revises: e7b2c4d9f1a3
Create Date: 2026-12-27 00:00:00

새 테이블만 만든다. 기존 테이블과 데이터는 건드리지 않는다.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a4d8f0b6c2e5"
down_revision: Union[str, None] = "e7b2c4d9f1a3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "position_mismatches",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("trading_mode", sa.String(), nullable=False),
        sa.Column("asset_class", sa.String(), nullable=False),
        sa.Column("symbol", sa.String(), nullable=False),
        sa.Column("app_quantity", sa.Float(), nullable=False),
        sa.Column("broker_quantity", sa.Float(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(), nullable=True),
    )
    # 끝나지 않은 차이는 모드와 종목마다 하나만
    op.create_index(
        "uq_position_mismatches_open", "position_mismatches", ["trading_mode", "symbol"], unique=True,
        postgresql_where=sa.text("resolved_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("position_mismatches")
