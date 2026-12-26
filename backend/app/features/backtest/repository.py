"""BacktestRepository 포트의 SQLAlchemy 구현체.

상태는 모두 조건부 UPDATE로 바꾼다. 같은 실행 요청이 두 번 전달되거나, 멈춘 것으로 처리된 뒤 늦게
끝난 워커가 결과를 덮어쓰는 일을 막기 위해서다.
"""

from dataclasses import asdict
from datetime import datetime

from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.backtest.models import BacktestRun, BacktestStatus, BacktestTrade
from app.features.backtest.ports import BacktestAlreadyRunningError, BacktestRepository, SimulationResult

_UNFINISHED = (BacktestStatus.QUEUED.value, BacktestStatus.RUNNING.value)
_INSERT_CHUNK = 1_000


class SqlAlchemyBacktestRepository(BacktestRepository):
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def add(self, run: BacktestRun) -> BacktestRun:
        self._db.add(run)
        try:
            await self._db.commit()
        except IntegrityError as exc:
            await self._db.rollback()
            if "uq_backtest_runs_one_active" not in str(exc.orig):
                raise
            raise BacktestAlreadyRunningError(
                "이미 진행 중인 백테스트가 있어요. 끝난 뒤 다시 시도해 주세요."
            ) from exc
        return run

    async def claim(self, run_id: int, now: datetime) -> BacktestRun | None:
        run = await self._db.scalar(
            update(BacktestRun)
            .where(BacktestRun.id == run_id, BacktestRun.status == BacktestStatus.QUEUED.value)
            .values(status=BacktestStatus.RUNNING.value, started_at=now)
            .returning(BacktestRun)
        )
        await self._db.commit()
        return run

    async def complete(self, run_id: int, result: SimulationResult, now: datetime) -> bool:
        summary = asdict(result)
        trades = summary.pop("trades")
        updated = await self._db.execute(
            update(BacktestRun)
            .where(BacktestRun.id == run_id, BacktestRun.status == BacktestStatus.RUNNING.value)
            .values(status=BacktestStatus.COMPLETED.value, finished_at=now, **summary)
        )
        if updated.rowcount == 1:
            for i in range(0, len(trades), _INSERT_CHUNK):
                await self._db.execute(
                    insert(BacktestTrade), [dict(t, run_id=run_id) for t in trades[i : i + _INSERT_CHUNK]]
                )
        await self._db.commit()
        return updated.rowcount == 1

    async def fail(self, run_id: int, message: str, now: datetime) -> bool:
        await self._db.rollback()  # DB 오류로 실패했을 때도 이어서 기록할 수 있게 한다
        return await self._fail_where(message, now, BacktestRun.id == run_id) == 1

    async def fail_stale(self, *, queued_before: datetime, started_before: datetime, now: datetime) -> int:
        not_started = await self._fail_where(
            "백테스트 실행기가 응답하지 않아요. 실행기가 켜져 있는지 확인해 주세요.", now,
            BacktestRun.status == BacktestStatus.QUEUED.value, BacktestRun.created_at < queued_before,
        )
        died = await self._fail_where(
            "실행 도중 백테스트가 멈췄어요. 다시 시도해 주세요.", now,
            BacktestRun.status == BacktestStatus.RUNNING.value, BacktestRun.started_at < started_before,
        )
        return not_started + died

    async def _fail_where(self, message: str, now: datetime, *conditions) -> int:
        result = await self._db.execute(
            update(BacktestRun)
            .where(BacktestRun.status.in_(_UNFINISHED), *conditions)
            .values(status=BacktestStatus.FAILED.value, error=message, finished_at=now)
            .execution_options(synchronize_session=False)
        )
        await self._db.commit()
        return result.rowcount

    async def list_for_user(self, user_id: int, strategy_id: int | None, limit: int) -> list[BacktestRun]:
        query = select(BacktestRun).where(BacktestRun.user_id == user_id)
        if strategy_id is not None:
            query = query.where(BacktestRun.strategy_id == strategy_id)
        rows = await self._db.scalars(query.order_by(BacktestRun.id.desc()).limit(limit))
        return list(rows)

    async def get_for_user(self, run_id: int, user_id: int) -> BacktestRun | None:
        return await self._db.scalar(
            select(BacktestRun).where(BacktestRun.id == run_id, BacktestRun.user_id == user_id)
        )

    async def list_trades(self, run_id: int) -> list[BacktestTrade]:
        rows = await self._db.scalars(
            select(BacktestTrade).where(BacktestTrade.run_id == run_id).order_by(BacktestTrade.entry_at)
        )
        return list(rows)
