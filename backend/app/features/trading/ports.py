"""trading 서비스/task가 의존하는 포트."""

from abc import ABC, abstractmethod

from app.features.trading.models import Order, Position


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
    async def record_fill_progress(
        self, order: Order, *, status: str, filled_quantity: float, avg_fill_price: float | None
    ) -> bool:
        """체결 진행 상황을 조건부로 기록한다 (compare-and-set).

        order 객체가 들고 있는 status/filled_quantity가 DB의 현재 값과 같을 때만 새 값으로 바꾸고
        True를 돌려준다. 다른 폴링이 먼저 같은 체결을 기록했으면 아무것도 바꾸지 않고 False를
        돌려준다 — 호출부는 False면 포지션/손익에 반영하지 않는다. 어느 쪽이든 order는 DB의
        최신 값으로 다시 읽힌다. 호출 전에 order 객체를 직접 수정하면 안 된다.
        """
        ...

    @abstractmethod
    async def add(self, order: Order) -> Order: ...

    @abstractmethod
    async def update(self, order: Order) -> Order: ...


class PositionRepository(ABC):
    @abstractmethod
    async def get_by_symbol(self, symbol: str) -> Position | None: ...

    @abstractmethod
    async def upsert(self, position: Position) -> Position: ...

    @abstractmethod
    async def list_all(self) -> list[Position]:
        """대시보드의 보유 포지션 요약(GET /positions)이 사용한다."""
        ...
