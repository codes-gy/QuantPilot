"""백테스트 요청, 조회(API 프로세스)와 실행(백테스트 워커)."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta

from app.core.exceptions import HistoricalPriceError, QuantPilotError
from app.core.logging import get_logger
from app.features.backtest.engine import simulate
from app.features.backtest.models import BacktestRun, BacktestStatus, BacktestTrade
from app.features.backtest.ports import BacktestError, BacktestRepository, EnqueueBacktest
from app.features.backtest.schemas import BacktestCreate
from app.features.broker.base import AssetClass
from app.features.market_data.factory import HISTORICAL_ASSET_CLASSES
from app.features.market_data.ports import CandleInterval, HistoricalPriceSource
from app.features.strategy.models import Strategy
from app.features.strategy.ports import StrategyRepository
from app.features.strategy.service import StrategyNotFoundError, validate_runnable

logger = get_logger(__name__)

# 봉 간격별 최대 기간. 어느 간격이든 봉이 1만 개를 넘지 않게 잡았다 (업비트 조회 최대 약 50번).
MAX_DAYS = {CandleInterval.M5: 31, CandleInterval.H1: 366, CandleInterval.D1: 1_826}
LIST_LIMIT = 20

# 실행 제한 시간. RUNNING_LIMIT은 워커의 강제 종료 시각(tasks.py의 time_limit)보다 길어야
# 아직 살아 있는 실행을 멈춘 것으로 잘못 처리하지 않는다.
EXECUTION_TIMEOUT = timedelta(minutes=5)
QUEUED_LIMIT = timedelta(minutes=5)
RUNNING_LIMIT = timedelta(minutes=10)

_CONFIG_FIELDS = (
    "name", "asset_class", "symbol", "entry_rule", "exit_rule", "max_position_size", "stop_loss_pct",
)


class BacktestNotFoundError(QuantPilotError):
    """없거나 다른 사용자의 백테스트."""


class BacktestUnavailableError(QuantPilotError):
    """실행 요청을 큐에 넣지 못함."""


def utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class BacktestService:
    def __init__(
        self,
        strategies: StrategyRepository,
        runs: BacktestRepository,
        enqueue: EnqueueBacktest,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self._strategies = strategies
        self._runs = runs
        self._enqueue = enqueue
        self._now = now

    async def request(self, user_id: int, payload: BacktestCreate) -> BacktestRun:
        strategy = await self._strategies.get(payload.strategy_id)
        if strategy is None:
            raise StrategyNotFoundError(f"strategy {payload.strategy_id} not found")
        validate_runnable(strategy)
        if AssetClass(strategy.asset_class) not in HISTORICAL_ASSET_CLASSES:
            raise BacktestError("국내 주식은 아직 과거 시세를 지원하지 않아요. 코인 전략만 백테스트할 수 있어요.")
        self._check_period(payload)

        await self._fail_stale()
        run = await self._runs.add(
            BacktestRun(
                user_id=user_id,
                strategy_id=strategy.id,
                strategy_config={field: getattr(strategy, field) for field in _CONFIG_FIELDS},
                interval=payload.interval.value,
                start_at=datetime.combine(payload.start, time.min),
                end_at=datetime.combine(payload.end + timedelta(days=1), time.min),
                initial_cash=payload.initial_cash,
                fee_rate=payload.fee_rate,
                status=BacktestStatus.QUEUED,
                created_at=self._now(),
            )
        )
        try:
            await asyncio.to_thread(self._enqueue, run.id)
        except Exception as exc:
            logger.exception("failed to enqueue backtest %s", run.id)
            message = "백테스트 실행 요청을 보내지 못했어요. 잠시 후 다시 시도해 주세요."
            await self._runs.fail(run.id, message, self._now())
            raise BacktestUnavailableError(message) from exc
        return run

    def _check_period(self, payload: BacktestCreate) -> None:
        if payload.start > payload.end:
            raise BacktestError("시작일은 종료일보다 늦을 수 없어요.")
        if payload.end > self._now().date():
            raise BacktestError("종료일은 오늘(UTC 기준) 이후일 수 없어요.")
        limit = MAX_DAYS[payload.interval]
        if (payload.end - payload.start).days + 1 > limit:
            raise BacktestError(f"{payload.interval.value} 봉은 최대 {limit}일까지 백테스트할 수 있어요.")

    async def _fail_stale(self) -> None:
        now = self._now()
        await self._runs.fail_stale(queued_before=now - QUEUED_LIMIT, started_before=now - RUNNING_LIMIT, now=now)

    async def list_runs(self, user_id: int, strategy_id: int | None) -> list[BacktestRun]:
        await self._fail_stale()
        return await self._runs.list_for_user(user_id, strategy_id, LIST_LIMIT)

    async def get_run(self, user_id: int, run_id: int) -> tuple[BacktestRun, list[BacktestTrade]]:
        await self._fail_stale()
        run = await self._runs.get_for_user(run_id, user_id)
        if run is None:
            raise BacktestNotFoundError("백테스트 결과를 찾을 수 없어요.")
        return run, await self._runs.list_trades(run_id)


async def execute_backtest(
    run_id: int, runs: BacktestRepository, prices: HistoricalPriceSource, now: Callable[[], datetime] = utc_now
) -> None:
    """백테스트 하나를 끝까지 실행한다. 어떤 오류든 실패 상태와 이유로 남기고 예외를 올리지 않는다."""
    run = await runs.claim(run_id, now())
    if run is None:
        logger.info("backtest %s is not waiting to run; skipping", run_id)
        return
    try:
        async with asyncio.timeout(EXECUTION_TIMEOUT.total_seconds()):
            strategy = Strategy(id=run.strategy_id, **run.strategy_config)
            bars = await prices.get_candles(
                AssetClass(strategy.asset_class), strategy.symbol, CandleInterval(run.interval), run.start_at, run.end_at
            )
            result = await simulate(strategy, bars, initial_cash=run.initial_cash, fee_rate=run.fee_rate)
        if not await runs.complete(run_id, result, now()):
            logger.warning("backtest %s finished after it was marked as failed; result dropped", run_id)
    except (HistoricalPriceError, BacktestError) as exc:
        await runs.fail(run_id, str(exc), now())
    except TimeoutError:
        await runs.fail(run_id, "백테스트가 너무 오래 걸려 멈췄어요. 기간을 줄여 주세요.", now())
    except Exception:
        logger.exception("backtest %s failed", run_id)
        await runs.fail(run_id, "백테스트 실행 중 오류가 나서 멈췄어요.", now())
