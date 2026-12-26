from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_current_user
from app.db.session import get_db
from app.features.account.models import User
from app.features.backtest.ports import BacktestAlreadyRunningError, BacktestError, EnqueueBacktest
from app.features.backtest.repository import SqlAlchemyBacktestRepository
from app.features.backtest.schemas import BacktestCreate, BacktestDetailOut, BacktestOut, BacktestTradeOut
from app.features.backtest.service import BacktestNotFoundError, BacktestService, BacktestUnavailableError
from app.features.backtest.tasks import enqueue_backtest
from app.features.strategy.repository import SqlAlchemyStrategyRepository
from app.features.strategy.service import InvalidStrategyError, StrategyNotFoundError

router = APIRouter(prefix="/backtests", tags=["backtests"])


def get_enqueue() -> EnqueueBacktest:
    return enqueue_backtest


def get_backtest_service(
    db: AsyncSession = Depends(get_db), enqueue: EnqueueBacktest = Depends(get_enqueue)
) -> BacktestService:
    return BacktestService(SqlAlchemyStrategyRepository(db), SqlAlchemyBacktestRepository(db), enqueue)


@router.post("", response_model=BacktestOut, status_code=202)
async def request_backtest(
    payload: BacktestCreate,
    user: User = Depends(get_current_user),
    service: BacktestService = Depends(get_backtest_service),
) -> BacktestOut:
    """백테스트를 대기열에 넣는다. 결과는 GET /backtests/{id}로 확인한다. 진행 중인 것이 있으면 409."""
    try:
        run = await service.request(user.id, payload)
    except StrategyNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (InvalidStrategyError, BacktestError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except BacktestAlreadyRunningError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except BacktestUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return BacktestOut.model_validate(run)


@router.get("", response_model=list[BacktestOut])
async def list_backtests(
    strategy_id: int | None = None,
    user: User = Depends(get_current_user),
    service: BacktestService = Depends(get_backtest_service),
) -> list[BacktestOut]:
    """내가 요청한 백테스트를 최신순으로 최대 20개 돌려준다 (거래 목록 제외)."""
    return [BacktestOut.model_validate(run) for run in await service.list_runs(user.id, strategy_id)]


@router.get("/{run_id}", response_model=BacktestDetailOut)
async def get_backtest(
    run_id: int,
    user: User = Depends(get_current_user),
    service: BacktestService = Depends(get_backtest_service),
) -> BacktestDetailOut:
    try:
        run, trades = await service.get_run(user.id, run_id)
    except BacktestNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return BacktestDetailOut(
        **BacktestOut.model_validate(run).model_dump(),
        trades=[BacktestTradeOut.model_validate(t) for t in trades],
    )
