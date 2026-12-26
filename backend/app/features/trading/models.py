from datetime import datetime
from enum import StrEnum

from sqlalchemy import Index, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class OrderStatus(StrEnum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    FILLED = "filled"
    PARTIALLY_FILLED = "partially_filled"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    # 브로커에 주문을 보냈지만 접수 여부를 알 수 없음 (응답 대기 중 타임아웃 등).
    # 사람이 증권사 주문 내역을 확인해 정리하기 전까지 최종 상태로 보지 않는다.
    UNKNOWN = "unknown"


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    # 재시도 시 중복 주문 방지용 멱등성 키 (unique). Celery task 재시도 시 이 값으로 먼저 조회한다.
    client_order_id: Mapped[str] = mapped_column(unique=True, index=True)
    broker_order_id: Mapped[str | None]

    strategy_id: Mapped[int | None] = mapped_column(index=True)
    asset_class: Mapped[str]
    symbol: Mapped[str] = mapped_column(index=True)
    side: Mapped[str]  # buy | sell
    order_type: Mapped[str]  # market | limit
    quantity: Mapped[float]
    price: Mapped[float | None]

    status: Mapped[str] = mapped_column(default=OrderStatus.PENDING)
    filled_quantity: Mapped[float] = mapped_column(default=0.0)
    avg_fill_price: Mapped[float | None]

    trading_mode: Mapped[str]  # paper | live — 어떤 모드에서 나간 주문인지 반드시 기록
    created_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=datetime.utcnow, onupdate=datetime.utcnow)


class Position(Base):
    __tablename__ = "positions"
    # 모의/실전 포지션은 같은 종목이라도 별개다 — 모의 포지션을 근거로 실전 매도가 나가면 안 된다.
    __table_args__ = (UniqueConstraint("trading_mode", "symbol", name="uq_positions_trading_mode_symbol"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    trading_mode: Mapped[str] = mapped_column(index=True)  # paper | live
    asset_class: Mapped[str]
    symbol: Mapped[str] = mapped_column(index=True)
    quantity: Mapped[float]
    avg_entry_price: Mapped[float]
    updated_at: Mapped[datetime] = mapped_column(default=datetime.utcnow, onupdate=datetime.utcnow)


class PositionMismatch(Base):
    """증권사 잔고와 앱 포지션의 수량 차이 (reconciliation.py).

    confirmed_at이 비어 있으면 한 번 본 후보, 채워져 있으면 확정된 차이다. 확정되고 resolved_at이 빈 동안
    그 종목의 신규 매수를 막는다. 풀린 행은 기록으로 남긴다.
    """

    __tablename__ = "position_mismatches"
    __table_args__ = (
        Index(
            "uq_position_mismatches_open", "trading_mode", "symbol", unique=True,
            postgresql_where=text("resolved_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    trading_mode: Mapped[str]
    asset_class: Mapped[str]
    symbol: Mapped[str]
    app_quantity: Mapped[float]  # 마지막으로 비교한 값
    broker_quantity: Mapped[float]
    first_seen_at: Mapped[datetime]
    confirmed_at: Mapped[datetime | None]
    resolved_at: Mapped[datetime | None]
