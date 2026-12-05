"""GET /api/v1/metrics — 주문 처리 지표(Redis 공유)와 이 API 프로세스의 지표를 Prometheus 텍스트로 보여준다.

다른 API처럼 로그인이 필요하다 (주문 수·체결 수도 외부에 보일 정보가 아니다).
"""

from fastapi import APIRouter, Depends
from fastapi.responses import PlainTextResponse

from app.core.deps import get_current_user
from app.core.logging import get_logger
from app.core.metrics import RedisOrderMetrics, metrics, render_prometheus

logger = get_logger(__name__)

router = APIRouter(tags=["metrics"], dependencies=[Depends(get_current_user)])


@router.get("/metrics", response_class=PlainTextResponse)
async def read_metrics() -> str:
    try:
        shared = await RedisOrderMetrics().read_all()
    except Exception:
        logger.warning("could not read shared metrics from Redis", exc_info=True)
        shared = {}
    return render_prometheus(shared, metrics.snapshot())
