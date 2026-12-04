"""활성 전략을 실시간 시세에 반응시켜 평가하는 상시 구동 프로세스.

Redis 시세 pub/sub을 구독하다가 틱이 들어올 때마다 해당 심볼을 감시하는 전략만 골라
evaluate 하는 이벤트 기반 구조 — polling 대신 이 방식을 쓰는 이유는 초 단위 미만의
반응 지연을 없애기 위함. 신호가 발생하면 risk.guard를 통과한 뒤 trading.tasks의
Celery task로 실행을 위임한다 (주문 자체는 재시도가 필요한 부수효과라 Celery가 적합).

활성 전략 목록은 REFRESH_INTERVAL_SECONDS마다 DB에서 다시 읽어 구독 심볼을 갱신한다
(전략을 새로 추가/일시정지해도 재배포 없이 다음 주기에 반영됨). Redis pub/sub 자체는
런타임에 구독을 추가/해제할 수 있지만, 여기서는 구현 단순성을 위해 매 주기마다
구독을 통째로 재시작하는 방식을 쓴다 — 개인용 프로젝트 규모(전략 수가 적음)에서는
재구독 비용이 무시할 만하다.

실행: python -m app.features.strategy.runner
"""

import asyncio
import time
import uuid
from collections import defaultdict

from app.core.config import get_settings
from app.core.exceptions import RiskLimitExceededError
from app.core.logging import configure_logging, get_logger
from app.db.session import AsyncSessionLocal
from app.features.broker.base import AssetClass
from app.features.market_data.factory import get_price_cache
from app.features.notification.factory import get_notification_service
from app.features.risk.guard import RiskGuard
from app.features.risk.redis_repository import RedisDailyPnlRepository, RedisKillSwitchRepository
from app.features.strategy.engine import MarketSnapshot, Signal, evaluate_entry, evaluate_exit
from app.features.strategy.models import Strategy
from app.features.strategy.repository import SqlAlchemyStrategyRepository
from app.features.strategy.submit_guard import SubmitGuard
from app.features.trading.repository import SqlAlchemyOrderRepository, SqlAlchemyPositionRepository
from app.features.trading.tasks import submit_order_task

logger = get_logger(__name__)

REFRESH_INTERVAL_SECONDS = 30
MAX_PRICE_HISTORY = 200
# 중복 제출/손절 후 즉시 재매수 방지 (규칙은 submit_guard.py 참고).
_submit_guard = SubmitGuard()


async def _load_active_strategies() -> list[Strategy]:
    async with AsyncSessionLocal() as db:
        return await SqlAlchemyStrategyRepository(db).list_active()


async def _has_open_order(symbol: str) -> bool:
    async with AsyncSessionLocal() as db:
        return await SqlAlchemyOrderRepository(db, get_settings().trading_mode.value).has_open_order(symbol)


async def _current_position_qty_and_entry(symbol: str) -> tuple[float, float] | None:
    """(수량, 평균진입가) — 포지션이 없으면 None."""
    async with AsyncSessionLocal() as db:
        position = await SqlAlchemyPositionRepository(db, get_settings().trading_mode.value).get_by_symbol(symbol)
        if position is None or position.quantity <= 0:
            return None
        return position.quantity, position.avg_entry_price


async def _evaluate_strategy(
    strategy: Strategy, snapshot: MarketSnapshot, risk_guard: RiskGuard
) -> None:
    position = await _current_position_qty_and_entry(strategy.symbol)
    signal = Signal.HOLD

    # 1. 보유 포지션이 있으면 손절 조건부터 확인 — exit_rule과 무관하게 항상 강제 청산.
    if position is not None:
        qty, entry_price = position
        try:
            await risk_guard.check_stop_loss(
                strategy.symbol, entry_price, snapshot.price, strategy.stop_loss_pct
            )
        except RiskLimitExceededError as exc:
            logger.warning("stop-loss triggered: %s", exc)
            signal = Signal.SELL

    # 2. 손절이 아니면 전략의 exit_rule로 일반 청산 신호 평가.
    if signal is Signal.HOLD and position is not None and strategy.exit_rule:
        signal = evaluate_exit(strategy.exit_rule, snapshot)

    # 3. 청산 신호가 없고, 기존 포지션도 없을 때만 신규 진입(entry_rule) 평가.
    #    (포지션이 이미 있는데 추가 매수하는 피라미딩은 이 엔진에서 아직 지원하지 않음)
    if signal is Signal.HOLD and position is None and strategy.entry_rule:
        candidate = evaluate_entry(strategy.entry_rule, snapshot)
        _submit_guard.entry_evaluated(strategy.id, candidate)
        # TODO: 지금은 max_position_size 전량을 한 번에 매수하는 단순 사이징이다.
        #       분할 매수/자금 배분 등 정교한 사이징 규칙은 이후 개선 대상.
        # 포지션 한도(보유 수량 + 미체결 매수 + 이번 수량)는 주문 직전 워커의 OrderExecutionFacade가
        # DB 기준으로 확인한다. 예전에는 여기서도 check_position_size(0 + 한도, 한도)를 불렀는데,
        # 포지션이 없을 때만 진입하므로 항상 통과하는 검사라 지웠다 (피라미딩을 넣을 때 다시 설계).
        signal = candidate

    if signal is Signal.HOLD:
        return

    # 중복 주문 방지: 방향별 쿨다운/재진입 대기 중이거나, 이 종목에 아직 체결/취소되지 않은
    # 주문이 있으면 이번 신호는 건너뛴다 (체결이 확정돼 포지션이 갱신된 뒤 다음 틱에서 다시 판단).
    if not _submit_guard.allows(strategy.id, signal, time.monotonic()):
        return
    if await _has_open_order(strategy.symbol):
        return

    quantity = position[0] if signal is Signal.SELL and position is not None else strategy.max_position_size
    submit_order_task.delay(
        client_order_id=str(uuid.uuid4()),
        symbol=strategy.symbol,
        side=signal.value,
        quantity=quantity,
        asset_class=strategy.asset_class,
        strategy_id=strategy.id,
    )
    _submit_guard.record(strategy.id, signal, time.monotonic())
    logger.info("submitted %s order for strategy %s (%s)", signal.value, strategy.id, strategy.symbol)


def _strategies_by_symbol(strategies: list[Strategy], asset_class: AssetClass) -> dict[str, Strategy]:
    """종목별 활성 전략. 포지션은 종목당 하나라 한 종목은 한 전략만 매매해야 한다.

    켜기 API가 중복을 막지만(StrategyService), 그 검사 이전에 켜졌거나 동시에 켜진 전략이
    있으면 어느 전략이 포지션 주인인지 알 수 없다 — 그 종목은 아무 전략도 평가하지 않는다.
    """
    grouped: dict[str, list[Strategy]] = defaultdict(list)
    for strategy in strategies:
        if strategy.asset_class == asset_class.value:
            grouped[strategy.symbol].append(strategy)

    result: dict[str, Strategy] = {}
    for symbol, owners in grouped.items():
        if len(owners) > 1:
            logger.error(
                "symbol %s has %d active strategies %s; not trading it until only one is active",
                symbol, len(owners), [s.id for s in owners],
            )
            continue
        result[symbol] = owners[0]
    return result


async def _run_asset_class(asset_class: AssetClass, risk_guard: RiskGuard) -> None:
    price_cache = get_price_cache()
    price_history: dict[str, list[float]] = defaultdict(list)

    while True:
        symbol_strategies = _strategies_by_symbol(await _load_active_strategies(), asset_class)
        watched_symbols = list(symbol_strategies.keys())

        if not watched_symbols:
            logger.info(
                "no active %s strategies; rechecking in %ss", asset_class.name, REFRESH_INTERVAL_SECONDS
            )
            await asyncio.sleep(REFRESH_INTERVAL_SECONDS)
            continue

        logger.info(
            "subscribing %s to %d symbol(s): %s", asset_class.name, len(watched_symbols), watched_symbols
        )
        subscription = price_cache.subscribe(asset_class, watched_symbols)
        cycle_deadline = time.monotonic() + REFRESH_INTERVAL_SECONDS

        while time.monotonic() < cycle_deadline:
            try:
                remaining = max(cycle_deadline - time.monotonic(), 0.1)
                data = await asyncio.wait_for(subscription.__anext__(), timeout=remaining)
            except (TimeoutError, StopAsyncIteration):
                break

            symbol = data["symbol"]
            history = price_history[symbol]
            history.append(data["price"])
            if len(history) > MAX_PRICE_HISTORY:
                del history[: len(history) - MAX_PRICE_HISTORY]

            snapshot = MarketSnapshot(symbol=symbol, price=data["price"], price_history=list(history))

            if not await risk_guard.is_trading_allowed():
                continue

            strategy = symbol_strategies.get(symbol)
            if strategy is None:
                continue
            try:
                await _evaluate_strategy(strategy, snapshot, risk_guard)
            except Exception:
                # 한 전략의 평가 오류가 같은 자산군의 다른 전략 감시까지 멈추지 않게 한다.
                logger.exception("strategy %s evaluation failed", strategy.id)

        await subscription.aclose()


async def run() -> None:
    configure_logging()
    settings = get_settings()
    settings.assert_safe_to_start()  # 주문 신호를 내는 프로세스라 API와 똑같이 기동 전에 검사한다
    risk_guard = RiskGuard(
        kill_switch=RedisKillSwitchRepository(),
        notifier=get_notification_service(),
        daily_pnl=RedisDailyPnlRepository(settings.trading_mode.value),
        daily_loss_limit_krw=settings.daily_loss_limit_krw,
    )
    await asyncio.gather(
        _run_asset_class(AssetClass.KR_STOCK, risk_guard),
        _run_asset_class(AssetClass.CRYPTO, risk_guard),
    )


if __name__ == "__main__":
    asyncio.run(run())
