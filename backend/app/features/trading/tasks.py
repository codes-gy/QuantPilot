"""주문 실행 Celery task. 부수효과(실제 브로커 API 호출)가 있는 유일한 지점이므로
재시도/멱등성 처리가 이 모듈에 집중된다.

흐름: strategy.runner가 신호 감지 -> delay() 호출 -> 워커가 OrderExecutionFacade에 위임
     (리스크 재확인 -> 주문 기록 -> BrokerAdapter.place_order -> 결과 반영, 전부 파사드 안에서 처리)

Celery task 자체는 동기 컨텍스트이므로, 매 실행마다 독립된 DB 세션을 열고
run_async(asyncio.run + 루프별 연결 정리)로 파사드(비동기)를 호출한다 — FastAPI 요청 스코프 세션과는 무관하다.
"""

from app.celery_app import celery_app
from app.core.async_runner import run_async
from app.core.config import get_settings
from app.core.exceptions import BrokerAPIError, KillSwitchEngagedError, RiskLimitExceededError
from app.core.logging import get_logger
from app.db.session import AsyncSessionLocal
from app.features.broker.base import AssetClass
from app.features.broker.factory import get_broker_adapter
from app.features.notification.factory import get_notification_service
from app.features.risk.guard import RiskGuard
from app.features.risk.redis_repository import RedisDailyPnlRepository, RedisKillSwitchRepository
from app.features.risk.repository import SqlAlchemyKillSwitchAuditLogRepository
from app.features.strategy.models import StrategyStatus
from app.features.strategy.repository import SqlAlchemyStrategyRepository
from app.features.trading.facade import OrderExecutionFacade
from app.features.trading.repository import SqlAlchemyOrderRepository, SqlAlchemyPositionRepository

logger = get_logger(__name__)


async def _submit_order(
    *,
    client_order_id: str,
    symbol: str,
    side: str,
    asset_class: str,
    quantity: float,
    order_type: str,
    price: float | None,
    strategy_id: int | None,
) -> str:
    settings = get_settings()
    async with AsyncSessionLocal() as db:
        # 포지션 한도는 신호 시점이 아니라 실행 시점의 전략 설정으로 다시 확인한다.
        # 전략이 없거나 그 사이 일시정지됐으면 한도를 None으로 넘겨 매수를 거부하게 한다
        # (매도는 한도와 무관하게 보유 수량 이내에서만 허용된다).
        strategy = await SqlAlchemyStrategyRepository(db).get(strategy_id) if strategy_id is not None else None
        max_position_size = (
            strategy.max_position_size
            if strategy is not None and strategy.status == StrategyStatus.ACTIVE
            else None
        )
        facade = OrderExecutionFacade(
            orders=SqlAlchemyOrderRepository(db, settings.trading_mode.value),
            positions=SqlAlchemyPositionRepository(db, settings.trading_mode.value),
            risk_guard=RiskGuard(
                kill_switch=RedisKillSwitchRepository(),
                notifier=get_notification_service(),
                daily_pnl=RedisDailyPnlRepository(settings.trading_mode.value),
                daily_loss_limit_krw=settings.daily_loss_limit_krw,
                audit_log=SqlAlchemyKillSwitchAuditLogRepository(db),
            ),
            broker=get_broker_adapter(AssetClass(asset_class)),
        )
        order = await facade.submit_order(
            symbol=symbol,
            side=side,
            asset_class=asset_class,
            quantity=quantity,
            order_type=order_type,
            price=price,
            client_order_id=client_order_id,
            strategy_id=strategy_id,
            trading_mode=settings.trading_mode.value,
            max_position_size=max_position_size,
        )
        return order.client_order_id


@celery_app.task(
    bind=True,
    max_retries=3,
    default_retry_delay=2,
    autoretry_for=(BrokerAPIError,),
)
def submit_order_task(
    self,
    *,
    client_order_id: str,
    symbol: str,
    side: str,
    quantity: float,
    asset_class: str = AssetClass.KR_STOCK.value,
    order_type: str = "market",
    price: float | None = None,
    strategy_id: int | None = None,
) -> str:
    """client_order_id는 호출부(strategy.runner)가 신호 발생 시점에 미리 발급해 넘겨야
    한다 — 그래야 이 task가 재시도돼도 매번 동일한 키로 브로커에 전송되어 중복 주문을
    막을 수 있다.

    KillSwitchEngagedError/RiskLimitExceededError는 재시도 대상이 아니다 — 비상 정지나
    리스크 한도 초과는 시간이 지난다고 해결되는 문제가 아니므로 즉시 실패시키고
    감사 로그(RiskGuard가 이미 알림을 보낸다)에 맡긴다.
    """
    try:
        return run_async(
            _submit_order(
                client_order_id=client_order_id,
                symbol=symbol,
                side=side,
                asset_class=asset_class,
                quantity=quantity,
                order_type=order_type,
                price=price,
                strategy_id=strategy_id,
            )
        )
    except (KillSwitchEngagedError, RiskLimitExceededError):
        raise


async def _poll_pending_order_fills() -> int:
    """미체결(PENDING/ACCEPTED/PARTIALLY_FILLED) 상태인 주문들의 체결 여부를 브로커에
    확인하고, 새로 체결된 만큼 포지션/손익에 반영한다. 반환값은 이번 실행에서 확인한
    주문 수(로그/모니터링용).

    place_order 응답에 이미 체결 정보가 포함되는 브로커(테스트 더블 등)는 submit_order()
    시점에 이미 최종 상태가 되어 list_pending()에 애초에 걸리지 않으므로, 이 폴링은
    KIS처럼 접수와 체결이 분리된 브로커에서만 실제로 의미가 있다.
    """
    settings = get_settings()
    checked = 0
    async with AsyncSessionLocal() as db:
        orders_repo = SqlAlchemyOrderRepository(db, settings.trading_mode.value)
        facades: dict[str, OrderExecutionFacade] = {}

        def facade_for(asset_class: str) -> OrderExecutionFacade:
            # 주문마다 자기 자산군(KIS 주식 / Upbit 코인) 브로커로 체결을 확인해야 한다.
            if asset_class not in facades:
                facades[asset_class] = OrderExecutionFacade(
                    orders=orders_repo,
                    positions=SqlAlchemyPositionRepository(db, settings.trading_mode.value),
                    risk_guard=RiskGuard(
                        kill_switch=RedisKillSwitchRepository(),
                        notifier=get_notification_service(),
                        daily_pnl=RedisDailyPnlRepository(settings.trading_mode.value),
                        daily_loss_limit_krw=settings.daily_loss_limit_krw,
                        audit_log=SqlAlchemyKillSwitchAuditLogRepository(db),
                    ),
                    broker=get_broker_adapter(AssetClass(asset_class)),
                )
            return facades[asset_class]

        pending_orders = await orders_repo.list_pending()
        for order in pending_orders:
            checked += 1
            try:
                await facade_for(order.asset_class).poll_and_apply_fill(order)
            except BrokerAPIError:
                logger.warning(
                    "failed to poll fill status for order %s, will retry next cycle", order.client_order_id
                )
                continue

    return checked


@celery_app.task
def poll_pending_order_fills() -> int:
    """celery-beat 주기 작업. 접수 확인만 반환하는 브로커(KIS)의 체결 여부를 짧은 주기로
    확인해서 포지션/일일 손실 한도 서킷브레이커에 반영한다 (자세한 배경은
    ARCHITECTURE.md 참고).
    """
    return run_async(_poll_pending_order_fills())
