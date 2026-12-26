"""백테스트 실행 Celery task.

주문 task와 다른 큐를 쓴다. 같은 워커에서 돌면 백테스트가 끝날 때까지 주문, 손절, 체결 확인이
밀린다. 이 큐는 동시 실행 1개짜리 전용 워커(docker-compose의 celery-backtest-worker)가 처리한다.
"""

from app.celery_app import celery_app
from app.core.async_runner import run_async
from app.db.session import AsyncSessionLocal
from app.features.backtest.repository import SqlAlchemyBacktestRepository
from app.features.backtest.service import execute_backtest
from app.features.market_data.factory import get_historical_price_source

BACKTEST_QUEUE = "backtest"


async def _run(run_id: int) -> None:
    async with AsyncSessionLocal() as db, AsyncSessionLocal() as price_db:
        await execute_backtest(run_id, SqlAlchemyBacktestRepository(db), get_historical_price_source(price_db))


# time_limit: 코드의 제한 시간(5분)으로도 멈추지 않을 때 워커 프로세스를 강제 종료하는 상한
@celery_app.task(queue=BACKTEST_QUEUE, time_limit=6 * 60)
def run_backtest_task(run_id: int) -> None:
    run_async(_run(run_id))


def enqueue_backtest(run_id: int) -> None:
    # Redis가 꺼져 있으면 오래 재시도하지 않고 바로 실패를 알린다.
    run_backtest_task.apply_async(args=[run_id], retry=False)
