"""증권사 잔고와 앱 포지션(positions)을 비교해, 차이가 이어지면 기록하고 알린다.

확정된 차이가 있는 종목은 OrderExecutionFacade가 신규 매수를 거부한다. 매도와 손절은 막지 않고, 포지션도 스스로
고치지 않는다. 어느 쪽이 맞는지는 사람이 증권사 내역을 보고 정한다 (docs/adr/0020, docs/runbook.md 4-1절).
"""

from datetime import datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from app.core.logging import get_logger
from app.features.broker.base import AssetClass, Balance
from app.features.notification.service import NotificationService
from app.features.trading.models import PositionMismatch
from app.features.trading.ports import PositionMismatchRepository, TradingUnitOfWork

logger = get_logger(__name__)

# 같은 차이가 이만큼 지난 뒤에도 보여야 확정한다. 대조 주기(5분, celery_app.py)보다 짧아서 연속 두 번이면 확정되고,
# 겹치거나 밀려서 잇달아 돈 실행만으로는 확정되지 않는다.
CONFIRM_AFTER = timedelta(minutes=4)
# 코인 수량은 소수 8자리다. 앱이 체결 수량을 더하고 빼며 생기는 실수 오차를 차이로 보지 않는다.
_TOLERANCE = 1e-7
_KST = ZoneInfo("Asia/Seoul")


class BalanceSource(Protocol):
    async def get_balance(self) -> Balance: ...


def in_reconcile_hours(asset_class: AssetClass, now: datetime) -> bool:
    """국내 주식은 평일 08시부터 18시(KST)까지만 비교한다. 장 시작 전과 마감 뒤 확인을 포함하고, 잔고가 바뀌지 않고
    증권사 점검이 있는 밤과 주말은 뺀다. 휴장일은 따로 가리지 않는다. 코인은 하루 종일 비교한다.
    """
    if asset_class is not AssetClass.KR_STOCK:
        return True
    kst = now.astimezone(_KST)
    return kst.weekday() < 5 and 8 <= kst.hour < 18


def _same(a: float, b: float) -> bool:
    return abs(a - b) <= _TOLERANCE


class BalanceReconciler:
    def __init__(
        self,
        mismatches: PositionMismatchRepository,
        uow: TradingUnitOfWork,
        notifier: NotificationService,
        trading_mode: str,
    ) -> None:
        self._mismatches = mismatches
        self._uow = uow
        self._notifier = notifier
        self._mode = trading_mode

    async def reconcile(self, broker: BalanceSource, asset_class: AssetClass, now: datetime) -> None:
        """now는 UTC naive (다른 테이블의 시각과 같은 기준). 잔고 조회가 실패하면 아무것도 바꾸지 않고 예외를 올린다."""
        before = await self._mismatches.snapshot(asset_class.value)
        await self._uow.commit()  # 잔고를 조회하는 동안 트랜잭션을 열어 두지 않는다
        if not before.known_symbols:
            return
        held = (await broker.get_balance()).positions
        after = await self._mismatches.snapshot(asset_class.value)

        # 앱이 주문하거나 보유한 적 없는 종목은 사용자가 직접 산 것이라 비교하지 않는다.
        for symbol in sorted(before.known_symbols):
            app_quantity = after.quantities.get(symbol, 0.0)
            # 미체결 주문이 있거나 조회하는 사이 포지션이 바뀌었으면, 두 값이 서로 다른 시점의 것일 수 있다.
            comparable = (
                symbol not in before.open_order_symbols
                and symbol not in after.open_order_symbols
                and before.quantities.get(symbol, 0.0) == app_quantity
            )
            await self._apply(asset_class, symbol, app_quantity, held.get(symbol, 0.0), comparable, now)

    async def _apply(
        self, asset_class: AssetClass, symbol: str, app: float, broker: float, comparable: bool, now: datetime
    ) -> None:
        event: tuple[str, str] | None = None
        numbers = f"[{self._mode}] {symbol} 앱 {app:g}, 증권사 {broker:g}"

        await self._uow.lock_symbol(symbol)  # 겹쳐 돈 대조가 같은 차이를 두 번 기록하거나 알리지 않게 한다
        row = await self._mismatches.get_open(symbol)
        if not comparable or _same(app, broker):
            if row is not None and row.confirmed_at is None:
                await self._mismatches.discard(row)
            elif row is not None and comparable:
                row.resolved_at = now
                event = ("balance_match", f"{numbers}. 수량이 다시 맞아 신규 매수를 풀었어요")
        elif row is None:
            await self._mismatches.add(
                PositionMismatch(
                    trading_mode=self._mode, asset_class=asset_class.value, symbol=symbol,
                    app_quantity=app, broker_quantity=broker, first_seen_at=now,
                )
            )
        else:
            if row.confirmed_at is None:
                if not _same(broker - app, row.broker_quantity - row.app_quantity):
                    row.first_seen_at = now  # 차이가 달라졌으면 처음부터 다시 센다
                elif now - row.first_seen_at >= CONFIRM_AFTER:
                    row.confirmed_at = now
                    event = (
                        "balance_mismatch",
                        f"{numbers}. 수량이 달라 이 종목의 신규 매수를 멈췄어요. 증권사 내역을 확인해 주세요",
                    )
            row.app_quantity, row.broker_quantity = app, broker
        await self._uow.commit()

        if event is not None:
            logger.warning("%s: %s", *event, extra={"event": event[0], "symbol": symbol, "trading_mode": self._mode})
            await self._notifier.notify(*event)
