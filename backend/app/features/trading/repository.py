"""OrderRepository / PositionRepository 포트의 SQLAlchemy 구현체.

두 저장소 모두 생성 시 trading_mode(paper/live)를 필수로 받고, 그 모드의 행만 읽고 쓴다.
같은 DB를 둔 채 TRADING_MODE를 바꿔도 다른 모드의 포지션·미체결 주문이 섞이지 않게 하기 위함이다.
"""

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import TradingMode
from app.features.trading.models import Order, OrderStatus, Position, PositionMismatch
from app.features.trading.ports import (
    HoldingsSnapshot,
    OrderRepository,
    PositionMismatchRepository,
    PositionRepository,
    TradingUnitOfWork,
)

_NON_FINAL_STATUSES = (
    OrderStatus.PENDING,
    OrderStatus.ACCEPTED,
    OrderStatus.PARTIALLY_FILLED,
    OrderStatus.UNKNOWN,
)
# 체결 확인 폴링 대상. UNKNOWN은 브로커에서도 상태를 확인하지 못한 주문이라 사람이 정리할
# 때까지 같은 종목을 계속 막되(has_open_order), 매 주기 다시 조회하지는 않는다.
_POLLED_STATUSES = (
    OrderStatus.PENDING,
    OrderStatus.ACCEPTED,
    OrderStatus.PARTIALLY_FILLED,
)


def _checked_mode(trading_mode: str) -> str:
    # TradingMode(...)는 모르는 값이면 ValueError — 오타로 빈 결과를 읽는 일이 없도록 한다.
    return TradingMode(trading_mode).value


class SqlAlchemyOrderRepository(OrderRepository):
    def __init__(self, db: AsyncSession, trading_mode: str) -> None:
        self._db = db
        self._mode = _checked_mode(trading_mode)

    async def list_recent(self, limit: int = 50) -> list[Order]:
        result = await self._db.execute(
            select(Order)
            .where(Order.trading_mode == self._mode)
            .order_by(Order.created_at.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def get_by_client_order_id(self, client_order_id: str) -> Order | None:
        result = await self._db.execute(
            select(Order).where(Order.client_order_id == client_order_id)
        )
        return result.scalar_one_or_none()

    async def list_pending(self) -> list[Order]:
        result = await self._db.execute(
            select(Order)
            .where(Order.trading_mode == self._mode)
            .where(Order.status.in_([s.value for s in _POLLED_STATUSES]))
            .where(Order.broker_order_id.is_not(None))  # 브로커에 아직 안 나간 주문은 폴링 대상 아님
            .order_by(Order.created_at.asc())
        )
        return list(result.scalars().all())

    async def has_open_order(self, symbol: str) -> bool:
        """해당 종목에 아직 최종 상태가 아닌 주문이 있는지. 전략 러너가 같은 신호로
        주문을 중복 제출하지 않도록 신규 주문 전에 확인한다.

        브로커 주문번호 없이 남은 PENDING/UNKNOWN 주문도 시간과 무관하게 "진행 중"으로 본다 —
        워커가 브로커 호출 도중 죽었거나 응답을 못 받은 주문은 실제로 접수됐을 수 있다.
        이런 주문은 사람이 증권사 주문 내역을 확인해 상태를 정리해야 풀린다 (docs/runbook.md).
        """
        result = await self._db.execute(
            select(Order.id)
            .where(Order.trading_mode == self._mode)
            .where(Order.symbol == symbol)
            .where(Order.status.in_([s.value for s in _NON_FINAL_STATUSES]))
            .limit(1)
        )
        return result.first() is not None

    async def open_buy_quantity(self, symbol: str) -> float:
        return await self._open_quantity(symbol, "buy")

    async def open_sell_quantity(self, symbol: str) -> float:
        return await self._open_quantity(symbol, "sell")

    async def _open_quantity(self, symbol: str, side: str) -> float:
        result = await self._db.execute(
            select(func.coalesce(func.sum(Order.quantity - Order.filled_quantity), 0.0))
            .where(Order.trading_mode == self._mode)
            .where(Order.symbol == symbol)
            .where(Order.side == side)
            .where(Order.status.in_([s.value for s in _NON_FINAL_STATUSES]))
        )
        return float(result.scalar_one())

    async def record_fill_progress(
        self, order: Order, *, status: str, filled_quantity: float, avg_fill_price: float | None
    ) -> bool:
        # 한 문장짜리 조건부 UPDATE라 Postgres가 행 잠금으로 직렬화한다. 동시에 들어온 두 폴링 중
        # 뒤에 온 쪽은 앞 트랜잭션이 커밋된 뒤 WHERE를 다시 평가해 0행이 된다.
        result = await self._db.execute(
            update(Order)
            .where(Order.id == order.id)
            .where(Order.trading_mode == self._mode)
            .where(Order.status == str(order.status))
            .where(Order.filled_quantity == order.filled_quantity)
            .values(
                status=str(status),
                filled_quantity=filled_quantity,
                avg_fill_price=avg_fill_price,
                updated_at=func.now(),
            )
            .execution_options(synchronize_session=False)
        )
        # 커밋하지 않는다: 이 UPDATE가 잡은 행 잠금은 포지션 변경과 함께 커밋될 때까지 유지돼서,
        # 겹친 폴링은 그동안 기다렸다가 0행이 된다 (TradingUnitOfWork.commit()).
        await self._db.refresh(order)
        return result.rowcount == 1

    async def add(self, order: Order) -> Order:
        self._db.add(order)
        await self._db.commit()
        await self._db.refresh(order)
        return order

    async def update(self, order: Order) -> Order:
        await self._db.commit()
        await self._db.refresh(order)
        return order

    async def stage(self, order: Order) -> Order:
        self._db.add(order)
        await self._db.flush()
        return order


class SqlAlchemyPositionRepository(PositionRepository):
    def __init__(self, db: AsyncSession, trading_mode: str) -> None:
        self._db = db
        self._mode = _checked_mode(trading_mode)

    async def get_by_symbol(self, symbol: str) -> Position | None:
        result = await self._db.execute(
            select(Position)
            .where(Position.trading_mode == self._mode)
            .where(Position.symbol == symbol)
            # 이 세션이 전에 읽어 둔 객체가 있어도 지금 DB 값으로 채운다. 그러지 않으면 lock_symbol로
            # 기다린 뒤에도 기다리기 전의 수량으로 계산한다.
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def upsert(self, position: Position) -> Position:
        if position.trading_mode is None:
            position.trading_mode = self._mode
        elif position.trading_mode != self._mode:
            raise ValueError(
                f"refusing to write {position.trading_mode} position through {self._mode} repository"
            )
        existing = await self.get_by_symbol(position.symbol)
        if existing is None:
            self._db.add(position)
        await self._db.flush()
        return existing or position

    async def list_all(self) -> list[Position]:
        # 잔고 0인 포지션(전량 매도 후 남은 레코드)은 대시보드에서 의미가 없으므로 제외한다.
        result = await self._db.execute(
            select(Position)
            .where(Position.trading_mode == self._mode)
            .where(Position.quantity != 0)
            .order_by(Position.symbol.asc())
        )
        return list(result.scalars().all())


    async def has_confirmed_mismatch(self, symbol: str) -> bool:
        result = await self._db.execute(
            select(PositionMismatch.id)
            .where(PositionMismatch.trading_mode == self._mode)
            .where(PositionMismatch.symbol == symbol)
            .where(PositionMismatch.confirmed_at.is_not(None))
            .where(PositionMismatch.resolved_at.is_(None))
        )
        return result.first() is not None


class SqlAlchemyPositionMismatchRepository(PositionMismatchRepository):
    def __init__(self, db: AsyncSession, trading_mode: str) -> None:
        self._db = db
        self._mode = _checked_mode(trading_mode)

    async def snapshot(self, asset_class: str) -> HoldingsSnapshot:
        positions = await self._db.execute(
            select(Position.symbol, Position.quantity)
            .where(Position.trading_mode == self._mode)
            .where(Position.asset_class == asset_class)
        )
        quantities = {symbol: quantity for symbol, quantity in positions}
        orders = await self._db.execute(
            select(Order.symbol, func.bool_or(Order.status.in_([s.value for s in _NON_FINAL_STATUSES])))
            .where(Order.trading_mode == self._mode)
            .where(Order.asset_class == asset_class)
            .group_by(Order.symbol)
        )
        has_open = {symbol: is_open for symbol, is_open in orders}
        return HoldingsSnapshot(
            quantities=quantities,
            open_order_symbols={symbol for symbol, is_open in has_open.items() if is_open},
            known_symbols=quantities.keys() | has_open.keys(),
        )

    async def get_open(self, symbol: str) -> PositionMismatch | None:
        result = await self._db.execute(
            select(PositionMismatch)
            .where(PositionMismatch.trading_mode == self._mode)
            .where(PositionMismatch.symbol == symbol)
            .where(PositionMismatch.resolved_at.is_(None))
        )
        return result.scalar_one_or_none()

    async def add(self, mismatch: PositionMismatch) -> None:
        self._db.add(mismatch)

    async def discard(self, mismatch: PositionMismatch) -> None:
        await self._db.delete(mismatch)


class SqlAlchemyTradingUnitOfWork(TradingUnitOfWork):
    """같은 AsyncSession을 쓰는 주문·포지션 저장소의 변경을 한 번에 커밋한다."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def lock_symbol(self, symbol: str) -> None:
        # 주문 행이 아직 없는 종목도 잠가야 해서 행 잠금 대신 advisory lock을 쓴다.
        # 프로세스가 죽으면 연결이 끊기면서 Postgres가 풀어 준다.
        await self._db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"order:{symbol}", 0))))

    async def commit(self) -> None:
        await self._db.commit()

    async def rollback(self) -> None:
        await self._db.rollback()
