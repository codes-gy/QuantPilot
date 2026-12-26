"""백테스트 서비스와 엔진이 의존하는 포트와 결과 타입."""

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from app.core.exceptions import QuantPilotError
from app.features.backtest.models import BacktestRun, BacktestTrade


class BacktestError(QuantPilotError):
    """백테스트를 계산할 수 없음. 메시지는 앱 화면에 그대로 보여 준다."""


class BacktestAlreadyRunningError(QuantPilotError):
    """이미 대기 중이거나 실행 중인 백테스트가 있음 (동시에 하나만 실행한다)."""


@dataclass(frozen=True)
class SimulatedTrade:
    """매수부터 매도까지 한 번. 끝까지 팔지 않았으면 exit_*와 pnl이 None이다."""

    entry_at: datetime
    entry_price: float  # 수수료를 넣지 않은 시가
    quantity: float
    fee: float  # 매수와 매도 수수료 합 (원)
    exit_at: datetime | None = None
    exit_price: float | None = None
    exit_reason: str | None = None  # stop_loss | exit_rule
    pnl: float | None = None  # 수수료를 뺀 실현손익 (원)


@dataclass(frozen=True)
class SimulationResult:
    candle_count: int
    final_equity: float
    total_return: float  # 0.01 = 1%
    buy_hold_return: float
    max_drawdown: float  # 0.2 = 고점 대비 20% 하락
    closed_trades: int
    win_rate: float | None  # 끝난 거래가 없으면 None
    rejected_orders: int
    trades: list[SimulatedTrade]


class BacktestRepository(ABC):
    @abstractmethod
    async def add(self, run: BacktestRun) -> BacktestRun:
        """대기 상태로 저장한다. 이미 대기/실행 중인 것이 있으면 BacktestAlreadyRunningError."""
        ...

    @abstractmethod
    async def claim(self, run_id: int, now: datetime) -> BacktestRun | None:
        """대기 중이면 실행 중으로 바꾸고 돌려준다. 이미 시작했거나 끝난 것이면 None."""
        ...

    @abstractmethod
    async def complete(self, run_id: int, result: SimulationResult, now: datetime) -> bool:
        """실행 중일 때만 결과와 거래 목록을 한 트랜잭션으로 저장한다."""
        ...

    @abstractmethod
    async def fail(self, run_id: int, message: str, now: datetime) -> bool:
        """아직 끝나지 않았을 때만 실패로 바꾼다."""
        ...

    @abstractmethod
    async def fail_stale(self, *, queued_before: datetime, started_before: datetime, now: datetime) -> int:
        """실행기가 꺼져 있거나 도중에 죽어 멈춘 백테스트를 실패로 바꾼다."""
        ...

    @abstractmethod
    async def list_for_user(self, user_id: int, strategy_id: int | None, limit: int) -> list[BacktestRun]: ...

    @abstractmethod
    async def get_for_user(self, run_id: int, user_id: int) -> BacktestRun | None: ...

    @abstractmethod
    async def list_trades(self, run_id: int) -> list[BacktestTrade]: ...


# 실행 요청을 큐에 넣는 함수 (Celery). 넣지 못하면 예외를 던진다.
EnqueueBacktest = Callable[[int], None]
