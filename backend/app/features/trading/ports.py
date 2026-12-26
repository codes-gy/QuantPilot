"""trading 서비스/task가 의존하는 포트."""

from abc import ABC, abstractmethod
from dataclasses import dataclass

from app.features.trading.models import Order, Position, PositionMismatch


class OrderRepository(ABC):
    @abstractmethod
    async def list_recent(self, limit: int = 50) -> list[Order]: ...

    @abstractmethod
    async def get_by_client_order_id(self, client_order_id: str) -> Order | None:
        """Celery task 재시도 시 중복 주문 방지용 조회."""
        ...

    @abstractmethod
    async def list_pending(self) -> list[Order]:
        """아직 최종 상태(FILLED/REJECTED/CANCELLED)에 도달하지 않은 주문 목록.
        체결 확인 폴링(poll_pending_order_fills)이 매 주기 이 목록을 조회한다.
        """
        ...

    @abstractmethod
    async def open_buy_quantity(self, symbol: str) -> float:
        """해당 종목의 최종 상태가 아닌 매수 주문 중 아직 체결되지 않은 수량 합계.
        주문 직전 포지션 한도 재확인(OrderExecutionFacade)이 보유 수량에 더해 계산한다.
        """
        ...

    @abstractmethod
    async def open_sell_quantity(self, symbol: str) -> float:
        """해당 종목의 최종 상태가 아닌 매도 주문 중 아직 체결되지 않은 수량 합계.
        이미 팔기로 한 수량이라, 매도 한도는 보유 수량에서 이만큼을 뺀 값이다.
        """
        ...

    @abstractmethod
    async def record_fill_progress(
        self, order: Order, *, status: str, filled_quantity: float, avg_fill_price: float | None
    ) -> bool:
        """체결 진행 상황을 조건부로 기록한다 (compare-and-set).

        order 객체가 들고 있는 status/filled_quantity가 DB의 현재 값과 같을 때만 새 값으로 바꾸고
        True를 돌려준다. 다른 폴링이 먼저 같은 체결을 기록했으면 아무것도 바꾸지 않고 False를
        돌려준다 — 호출부는 False면 포지션/손익에 반영하지 않는다. 어느 쪽이든 order는 DB의
        최신 값으로 다시 읽힌다. 호출 전에 order 객체를 직접 수정하면 안 된다.

        커밋하지 않는다. 포지션 변경과 함께 TradingUnitOfWork.commit()으로 한 번에 확정한다.
        """
        ...

    @abstractmethod
    async def add(self, order: Order) -> Order: ...

    @abstractmethod
    async def update(self, order: Order) -> Order:
        """주문 행 변경을 바로 확정(커밋)한다. 포지션 변경과 묶어야 하면 stage()를 쓴다."""
        ...

    @abstractmethod
    async def stage(self, order: Order) -> Order:
        """주문 행 변경을 지금 트랜잭션에 올리기만 하고 커밋하지 않는다 (TradingUnitOfWork가 확정)."""
        ...


class PositionRepository(ABC):
    @abstractmethod
    async def get_by_symbol(self, symbol: str) -> Position | None: ...

    @abstractmethod
    async def upsert(self, position: Position) -> Position:
        """포지션 변경을 지금 트랜잭션에 올린다. 커밋하지 않는다 (TradingUnitOfWork가 확정)."""
        ...

    @abstractmethod
    async def list_all(self) -> list[Position]:
        """대시보드의 보유 포지션 요약(GET /positions)이 사용한다."""
        ...

    @abstractmethod
    async def has_confirmed_mismatch(self, symbol: str) -> bool:
        """증권사 잔고와의 차이가 확정되어 신규 매수를 막아야 하는 종목인지 (reconciliation.py가 기록)."""
        ...


@dataclass(frozen=True)
class HoldingsSnapshot:
    """한 자산군에 대해 앱이 아는 보유 상태."""

    quantities: dict[str, float]  # positions에 행이 있는 종목 (0주 포함)
    open_order_symbols: set[str]  # 최종 상태가 아닌 주문(unknown 포함)이 있는 종목
    known_symbols: set[str]  # 앱이 보유했거나 주문한 적 있는 종목


class PositionMismatchRepository(ABC):
    @abstractmethod
    async def snapshot(self, asset_class: str) -> HoldingsSnapshot: ...

    @abstractmethod
    async def get_open(self, symbol: str) -> PositionMismatch | None:
        """아직 풀리지 않은 차이(후보 또는 확정). 돌려준 객체를 고치면 TradingUnitOfWork.commit()이 저장한다."""
        ...

    @abstractmethod
    async def add(self, mismatch: PositionMismatch) -> None: ...

    @abstractmethod
    async def discard(self, mismatch: PositionMismatch) -> None:
        """확정되기 전에 사라진 후보를 지운다."""
        ...


class TradingUnitOfWork(ABC):
    """주문 행과 포지션 변경을 한 트랜잭션으로 확정한다.

    체결 반영은 "주문 행 갱신 + 포지션 갱신"이 같이 커밋되거나 같이 사라져야 한다. 따로 커밋하면
    그 사이 프로세스가 죽었을 때 주문은 체결로 기록됐는데 포지션에는 빠진 상태가 남는다.
    """

    @abstractmethod
    async def lock_symbol(self, symbol: str) -> None:
        """이 트랜잭션이 끝날 때까지(커밋이나 롤백) 같은 종목의 다른 작업을 기다리게 한다.

        한도 확인과 주문 기록, 체결의 주문 행과 포지션 반영이 서로 끼어들지 않게 하는 잠금이다.
        브로커 호출은 이 잠금 밖에서 한다.
        """
        ...

    @abstractmethod
    async def commit(self) -> None: ...

    @abstractmethod
    async def rollback(self) -> None: ...
