"""주문 실행 Celery task. 부수효과(실제 브로커 API 호출)가 있는 유일한 지점이므로
만료와 중복 전송 방지 처리가 이 모듈과 파사드에 모여 있다 (주문 task는 자동 재시도하지 않는다).

흐름: strategy.runner가 신호 감지 -> delay() 호출 -> 워커가 OrderExecutionFacade에 위임
     (리스크 재확인 -> 주문 기록 -> BrokerAdapter.place_order -> 결과 반영, 전부 파사드 안에서 처리)

Celery task 자체는 동기 컨텍스트이므로, 매 실행마다 독립된 DB 세션을 열고
run_async(asyncio.run + 루프별 연결 정리)로 파사드(비동기)를 호출한다 — FastAPI 요청 스코프 세션과는 무관하다.
"""

import uuid
from datetime import UTC, datetime

from app.celery_app import celery_app
from app.core.async_runner import run_async
from app.core.config import get_settings
from app.core.exceptions import BrokerAPIError
from app.core.logging import get_logger
from app.core.metrics import RedisOrderMetrics
from app.db.redis import get_redis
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
from app.features.trading.reconciliation import BalanceReconciler, in_reconcile_hours
from app.features.trading.repository import (
    SqlAlchemyOrderRepository,
    SqlAlchemyPositionMismatchRepository,
    SqlAlchemyPositionRepository,
    SqlAlchemyTradingUnitOfWork,
)

logger = get_logger(__name__)

# 큐에서 이 시간을 넘긴 주문은 Celery가 실행하지 않고 버린다. 신호가 났을 때의 시세로 정한 주문이라 늦게 나가면
# 뜻이 달라진다. 버려진 주문은 주문 행을 만들지 않아 러너의 다음 신호를 막지 않는다.
# 매도 쿨다운(submit_guard.SELL_COOLDOWN_SECONDS, 15초)보다 길어야 한다. 손절 매도가 만료돼도 러너가 쿨다운마다
# 새로 내므로, 앞선 매도가 만료되기 전에 다음 매도가 큐에 들어와 워커가 풀렸을 때 유효한 매도가 남아 있다.
_ORDER_EXPIRES_SECONDS = 30

# 체결 확인 폴링 단일 실행 락. 한 번의 폴링이 beat 주기(10초)를 넘기면 다음 실행이 겹쳐 돌 수 있다
# (워커 동시 실행 수 > 1). TTL은 워커가 락을 쥔 채 죽어도 영원히 막히지 않게 하는 상한이다.
_POLL_LOCK_TTL_SECONDS = 120
# 내가 잡은 락일 때만 지운다 — TTL이 지나 다른 실행이 잡은 락을 늦게 끝난 실행이 지우지 않게.
_RELEASE_LOCK_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
)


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
            uow=SqlAlchemyTradingUnitOfWork(db),
            notifier=get_notification_service(),
            metrics=RedisOrderMetrics(),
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


@celery_app.task(bind=True, expires=_ORDER_EXPIRES_SECONDS)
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
    """client_order_id는 호출부(strategy.runner)가 신호 발생 시점에 미리 발급해 넘긴다.
    같은 키로 다시 들어온 주문은 파사드가 브로커로 다시 보내지 않는다.

    이 task는 자동 재시도하지 않는다. 브로커 오류 뒤 같은 주문을 다시 보내면, 첫 요청이
    실제로는 접수된 경우 중복 주문이 된다 (KIS에는 멱등성 키를 보낼 필드가 없다).
    확실히 접수되지 않은 실패는 주문을 REJECTED로 남기고, 다음 신호가 새 키로 다시 판단한다.
    """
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
                    uow=SqlAlchemyTradingUnitOfWork(db),
                    notifier=get_notification_service(),
                    metrics=RedisOrderMetrics(),
                )
            return facades[asset_class]

        # 주문 객체가 아니라 키만 들고 돈다. 아래에서 rollback하면 세션의 모든 객체가 만료돼서,
        # 미리 읽어 둔 다음 주문의 속성을 읽는 순간 비동기 지연 로딩 오류(MissingGreenlet)로 루프가 멈춘다.
        pending_ids = [order.client_order_id for order in await orders_repo.list_pending()]
        for client_order_id in pending_ids:
            checked += 1
            try:
                order = await orders_repo.get_by_client_order_id(client_order_id)
                if order is None:
                    continue
                await facade_for(order.asset_class).poll_and_apply_fill(order)
            except BrokerAPIError:
                logger.warning("failed to poll fill status for order %s, will retry next cycle", client_order_id)
                continue
            except Exception:
                # 체결 조회는 읽기 전용이라 다음 주기에 다시 해도 안전하다. 한 주문의 예상 못 한 오류
                # (httpx 연결 끊김 등)가 같은 주기의 나머지 주문 확인까지 막지 않게 한다.
                logger.exception("unexpected error while polling order %s, will retry next cycle", client_order_id)
                await db.rollback()
                continue

    return checked


def _poll_lock_key() -> str:
    return f"lock:poll-pending-order-fills:{get_settings().trading_mode.value}"


async def _poll_pending_order_fills_single_flight() -> int:
    """앞선 폴링이 아직 돌고 있으면 이번 실행은 건너뛴다 (반환값 0).

    이 락은 1차 방어다. 락이 TTL로 풀린 뒤 겹치는 경우까지 막기 위해, 실제 반영은
    OrderExecutionFacade가 주문 행을 조건부로 갱신(record_fill_progress)한 쪽만 한다.
    """
    redis = get_redis()
    key = _poll_lock_key()
    token = str(uuid.uuid4())
    if not await redis.set(key, token, nx=True, ex=_POLL_LOCK_TTL_SECONDS):
        logger.info("previous fill poll still running; skipping this cycle")
        return 0
    try:
        return await _poll_pending_order_fills()
    finally:
        await redis.eval(_RELEASE_LOCK_SCRIPT, 1, key, token)


@celery_app.task
def poll_pending_order_fills() -> int:
    """celery-beat 주기 작업. 접수 확인만 반환하는 브로커(KIS)의 체결 여부를 짧은 주기로
    확인해서 포지션/일일 손실 한도 서킷브레이커에 반영한다 (자세한 배경은
    ARCHITECTURE.md 참고).
    """
    return run_async(_poll_pending_order_fills_single_flight())


async def _reconcile_balances(now: datetime) -> None:
    mode = get_settings().trading_mode.value
    for asset_class in AssetClass:
        if not in_reconcile_hours(asset_class, now):
            continue
        async with AsyncSessionLocal() as db:
            reconciler = BalanceReconciler(
                SqlAlchemyPositionMismatchRepository(db, mode),
                SqlAlchemyTradingUnitOfWork(db),
                get_notification_service(),
                mode,
            )
            try:
                await reconciler.reconcile(
                    get_broker_adapter(asset_class), asset_class, now.astimezone(UTC).replace(tzinfo=None)
                )
            except NotImplementedError:
                # paper 코인은 시뮬레이션 체결이라 비교할 거래소 잔고가 없다. positions가 기준이다.
                logger.debug("no broker balance to compare for %s in %s mode", asset_class, mode)
            except Exception:
                # 조회 실패는 차이로 보지 않는다. 이미 막은 종목은 그대로 두고 다음 주기에 다시 확인한다.
                logger.warning("balance reconciliation failed for %s; will retry next cycle", asset_class, exc_info=True)


@celery_app.task
def reconcile_balances() -> None:
    """celery-beat 주기 작업. 증권사 잔고와 positions를 비교한다 (docs/adr/0020)."""
    run_async(_reconcile_balances(datetime.now(UTC)))
