"""시계열 시세 영속화 모델 (백테스트/분석용 — 실시간 조회는 Redis 캐시를 사용).

대용량 tick/candle 저장 시 PostgreSQL에 TimescaleDB 확장을 얹어 하이퍼테이블로
전환하는 것을 권장 (초기에는 일반 테이블 + 시간 인덱스로 시작).
"""

from datetime import datetime

from sqlalchemy import Index, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Candle(Base):
    __tablename__ = "candles"
    __table_args__ = (
        Index("ix_candles_symbol_ts", "asset_class", "symbol", "timestamp"),
        UniqueConstraint("asset_class", "symbol", "interval", "timestamp", name="uq_candles_bar"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_class: Mapped[str] = mapped_column(index=True)
    symbol: Mapped[str] = mapped_column(index=True)
    interval: Mapped[str]  # "5m", "1h", "1d" (ports.CandleInterval)
    timestamp: Mapped[datetime]  # 봉 시작 시각 (UTC naive)
    open: Mapped[float]
    high: Mapped[float]
    low: Mapped[float]
    close: Mapped[float]
    volume: Mapped[float]


class CandleCoverage(Base):
    """거래소에서 이미 받아 온 구간 [start_at, end_at).

    거래가 없던 시간은 거래소가 봉을 주지 않아서, candles에 행이 없다는 것만으로는 안 받은 것인지
    원래 없는 것인지 알 수 없다. 그래서 받은 구간을 따로 적어 둔다.
    """

    __tablename__ = "candle_coverage"
    __table_args__ = (Index("ix_candle_coverage_series", "asset_class", "symbol", "interval"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_class: Mapped[str]
    symbol: Mapped[str]
    interval: Mapped[str]
    start_at: Mapped[datetime]
    end_at: Mapped[datetime]
