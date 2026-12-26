"""주문 실행 파사드.

trading/tasks.py의 Celery task는 이 파사드 하나만 호출한다 — 리스크 재확인, 멱등성 체크,
브로커 API 호출, 주문/포지션 상태 갱신이라는 여러 단계를 하나의 유스케이스로 묶어
호출부(Celery task)가 각 컴포넌트를 직접 조립할 필요가 없게 한다.

파사드 자신은 SQLAlchemy도, Redis도, 특정 브로커도 모른다 — 생성자로 주입받은
포트(OrderRepository, PositionRepository, RiskGuard, BrokerAdapter)에만 의존한다.
"""

import time
import uuid
from typing import Protocol

from app.core.exceptions import BrokerAPIError, BrokerOrderStateUnknownError, RiskLimitExceededError
from app.core.logging import get_logger
from app.features.broker.base import BrokerAdapter, OrderRequest
from app.features.notification.service import NotificationService
from app.features.risk.guard import RiskGuard
from app.features.trading.models import Order, OrderStatus, Position
from app.features.trading.ports import OrderRepository, PositionRepository, TradingUnitOfWork

logger = get_logger(__name__)


class OrderMetrics(Protocol):
    """주문 처리 지표 (app.core.metrics.RedisOrderMetrics). 실패해도 예외를 올리지 않아야 한다."""

    async def incr(self, name: str, amount: float = 1, **labels: str) -> None: ...

    async def observe(self, name: str, value: float, **labels: str) -> None: ...


class _NoMetrics:
    async def incr(self, name: str, amount: float = 1, **labels: str) -> None:
        return None

    async def observe(self, name: str, value: float, **labels: str) -> None:
        return None


def _incremental_fill_price(
    *, previously_filled: float, previous_avg_price: float | None, filled_quantity: float, avg_fill_price: float
) -> float:
    """브로커가 주는 누적 평균 체결가에서 이번 신규 체결분의 단가를 구한다.

    누적 평균을 그대로 쓰면 부분체결이 여러 번 나뉜 주문의 평단가·실현손익이 틀어진다.
    이전 평균을 모르거나 계산 결과가 말이 안 되면(0 이하) 누적 평균을 쓰고 기록을 남긴다.
    """
    if previously_filled <= 0:
        return avg_fill_price
    if previous_avg_price is None:
        logger.warning("previous average fill price unknown; settling new fill at cumulative average")
        return avg_fill_price
    newly_filled = filled_quantity - previously_filled
    price = (avg_fill_price * filled_quantity - previous_avg_price * previously_filled) / newly_filled
    if price <= 0:
        logger.warning(
            "inconsistent cumulative fill (%s @ %s -> %s @ %s); settling at cumulative average",
            previously_filled, previous_avg_price, filled_quantity, avg_fill_price,
        )
        return avg_fill_price
    return price


class OrderExecutionFacade:
    def __init__(
        self,
        orders: OrderRepository,
        positions: PositionRepository,
        risk_guard: RiskGuard,
        broker: BrokerAdapter,
        uow: TradingUnitOfWork,
        notifier: NotificationService | None = None,
        metrics: OrderMetrics | None = None,
    ) -> None:
        # uow: 체결 반영(주문 행 + 포지션)을 한 트랜잭션으로 확정한다. 필수 인자다 — 빠뜨리면
        # 포지션 변경이 커밋되지 않거나 주문 행과 따로 커밋될 수 있어서 기본값을 두지 않는다.
        self._orders = orders
        self._positions = positions
        self._risk_guard = risk_guard
        self._broker = broker
        self._uow = uow
        self._metrics: OrderMetrics = metrics or _NoMetrics()
        self._notifier = notifier

    async def _notify(self, event_type: str, order: Order, detail: str = "") -> None:
        """주문 상태 변화를 앱에 알린다. 알림 실패가 주문 처리를 멈추면 안 된다."""
        if self._notifier is None:
            return
        message = f"[{order.trading_mode}] {order.symbol} {order.side} {order.quantity:g}"
        if detail:
            message = f"{message} — {detail}"
        try:
            await self._notifier.notify(event_type, message)
        except Exception:
            logger.exception("failed to send %s notification for order %s", event_type, order.client_order_id)

    async def submit_order(
        self,
        *,
        symbol: str,
        side: str,
        asset_class: str,
        quantity: float,
        order_type: str = "market",
        price: float | None = None,
        client_order_id: str | None = None,
        strategy_id: int | None = None,
        trading_mode: str = "paper",
        max_position_size: float | None = None,
    ) -> Order:
        """신호 발생 -> 리스크 재확인 -> 주문 기록 -> 브로커 제출 -> 결과 반영까지 전 과정을 담당.

        client_order_id는 호출부(전략 러너 등 최초 신호 발생 지점)에서 미리 발급해
        넘기는 것을 권장한다. 같은 task가 두 번 전달돼도 같은 키면 한 번만 보낸다.
        넘기지 않으면 이 호출 한정으로 새로 발급한다.

        max_position_size는 매수 주문에 필수다 — 값이 없으면 한도를 확인할 수 없으므로
        매수를 거부한다 (실패 시 주문하지 않는 쪽을 택한다).
        """
        client_order_id = client_order_id or str(uuid.uuid4())

        # 1~3은 종목 단위 잠금 안에서 한다. 큐에 밀린 같은 종목 주문이 여러 워커에서 함께 실행돼도, 뒤에 온 쪽은
        # 앞 주문이 기록(커밋)된 뒤에 한도를 계산한다. add()의 커밋이 잠금을 풀어서 브로커 호출은 잠금 밖이다.
        try:
            await self._uow.lock_symbol(symbol)

            # 1. 멱등성 체크. 같은 client_order_id가 다시 들어오면 브로커로 다시 보내지 않는다.
            #    PENDING으로 남은 주문도 마찬가지다: 이전 시도가 브로커 호출 도중 죽었다면 실제로는
            #    접수됐을 수 있으므로, 재전송 대신 그대로 돌려주고 사람이 확인하게 한다.
            existing = await self._orders.get_by_client_order_id(client_order_id)
            if existing is not None:
                await self._uow.commit()  # 바뀐 것은 없다. 잠금만 푼다.
                if existing.status in (OrderStatus.PENDING, OrderStatus.UNKNOWN):
                    logger.warning(
                        "order %s is %s with unknown broker outcome; not resending", client_order_id, existing.status
                    )
                else:
                    logger.info("order already processed, skipping resubmission: %s", client_order_id)
                return existing

            # 2. 리스크 재확인. kill switch는 신호 평가 시점과 실행 시점 사이에 바뀔 수 있어
            #    반드시 여기서 다시 체크한다.
            await self._risk_guard.assert_can_trade()

            # 2-1. 포지션 한도/보유 수량 재확인. 신호 평가 시점의 판단을 믿지 않고, 주문 직전에
            #      DB의 보유 수량과 미체결 수량으로 다시 계산한다.
            await self._assert_position_limits(
                symbol=symbol, side=side, quantity=quantity, max_position_size=max_position_size
            )

            # 3. 주문 레코드 선기록 (status=pending). 브로커 호출 전에 먼저 남겨야 감사 추적이 된다.
            order = await self._orders.add(
                Order(
                    client_order_id=client_order_id,
                    strategy_id=strategy_id,
                    asset_class=asset_class,
                    symbol=symbol,
                    side=side,
                    order_type=order_type,
                    quantity=quantity,
                    price=price,
                    status=OrderStatus.PENDING,
                    trading_mode=trading_mode,
                )
            )
        except BaseException:
            await self._rollback_quietly()  # 거부된 주문이 잠금을 쥔 채 남지 않게 한다
            raise

        # 4. 브로커 제출. 실패하면 주문을 최종 상태로 남기고 예외를 그대로 올린다 (재전송 없음).
        #    - 확실히 접수되지 않음(BrokerAPIError, 어댑터의 사전 검증 거부) -> REJECTED
        #      (NotImplementedError: Upbit 어댑터가 paper 모드에서 전송 전에 던진다)
        #    - 접수 여부를 모름(BrokerOrderStateUnknownError, 예상 못 한 예외) -> UNKNOWN
        #      UNKNOWN 주문은 has_open_order에 계속 잡혀 같은 종목 신규 주문을 막는다.
        started = time.monotonic()
        try:
            result = await self._broker.place_order(
                OrderRequest(
                    symbol=symbol,
                    side=side,
                    order_type=order_type,
                    quantity=quantity,
                    price=price,
                    client_order_id=client_order_id,
                )
            )
        except BrokerOrderStateUnknownError:
            await self._record_submit(order, "unknown", started)
            await self._mark_unknown(order)
            raise
        except (BrokerAPIError, RiskLimitExceededError, NotImplementedError) as exc:
            await self._record_submit(order, "rejected", started, reason=str(exc))
            order.status = OrderStatus.REJECTED
            await self._orders.update(order)
            await self._notify("order_rejected", order, str(exc))
            raise
        except Exception as exc:
            await self._record_submit(order, "unknown", started, reason=repr(exc))
            await self._mark_unknown(order)
            raise BrokerOrderStateUnknownError(f"unexpected error while placing order: {exc!r}") from exc
        await self._record_submit(order, str(result.status), started)

        # 5. 결과 반영 + 6. 체결분만큼 포지션 갱신 — 한 트랜잭션으로 확정한다. 중간에 실패하면
        #    둘 다 사라지고 주문 행은 브로커 호출 전 기록(PENDING, 주문번호 없음)으로 남아 그 종목을
        #    막는다. "FILLED인데 포지션은 그대로"가 남으면 러너가 같은 수량을 다시 팔 수 있다.
        filled = result.filled_quantity > 0 and result.avg_fill_price is not None
        realized_pnl = 0.0
        try:
            await self._uow.lock_symbol(symbol)
            order.broker_order_id = result.broker_order_id
            order.status = OrderStatus(result.status)
            order.filled_quantity = result.filled_quantity
            order.avg_fill_price = result.avg_fill_price
            order = await self._orders.stage(order)
            if filled:
                realized_pnl = await self._stage_fill(
                    order, filled_quantity=result.filled_quantity, fill_price=result.avg_fill_price
                )
            await self._uow.commit()
        except BaseException:
            logger.error(
                "order %s was %s at broker (%s) but recording it failed; it stays PENDING and blocks %s "
                "until checked manually",
                client_order_id, result.status, result.broker_order_id, symbol,
            )
            await self._rollback_quietly()
            raise

        # 7. 커밋된 뒤에만 손익 기록·알림 (롤백된 체결을 알리거나 손익에 넣지 않는다)
        if filled:
            await self._after_fill_committed(
                order, filled_quantity=result.filled_quantity, fill_price=result.avg_fill_price,
                realized_pnl=realized_pnl,
            )

        return order

    async def _record_submit(self, order: Order, outcome: str, started: float, reason: str | None = None) -> None:
        """브로커 제출 결과를 구조화 로그와 지표로 남긴다 (event=order_submitted)."""
        elapsed = time.monotonic() - started
        logger.info(
            "order %s submitted: %s",
            order.client_order_id, outcome,
            extra={
                "event": "order_submitted",
                "client_order_id": order.client_order_id,
                "trading_mode": order.trading_mode,
                "asset_class": order.asset_class,
                "symbol": order.symbol,
                "side": order.side,
                "quantity": order.quantity,
                "status": outcome,
                "broker_ms": round(elapsed * 1000, 1),
                **({"reason": reason} if reason else {}),
            },
        )
        await self._metrics.incr("orders_total", mode=order.trading_mode, side=order.side, outcome=outcome)
        await self._metrics.observe("order_broker_seconds", elapsed, mode=order.trading_mode)

    async def _rollback_quietly(self) -> None:
        try:
            await self._uow.rollback()
        except Exception:
            logger.exception("rollback failed")

    async def _mark_unknown(self, order: Order) -> None:
        order.status = OrderStatus.UNKNOWN
        await self._orders.update(order)
        logger.error(
            "order %s (%s %s %s) outcome UNKNOWN at broker — check the broker's order history and "
            "resolve it manually; new orders for this symbol stay blocked until then",
            order.client_order_id, order.symbol, order.side, order.quantity,
        )
        await self._notify("order_unknown", order, "접수 여부를 알 수 없어요. 증권사 주문 내역을 확인해 주세요")

    async def _assert_position_limits(
        self, *, symbol: str, side: str, quantity: float, max_position_size: float | None
    ) -> None:
        if quantity <= 0:
            raise RiskLimitExceededError(f"{symbol} order quantity must be positive: {quantity}")

        position = await self._positions.get_by_symbol(symbol)
        held = position.quantity if position is not None else 0.0

        if side == "buy":
            if max_position_size is None:
                raise RiskLimitExceededError(
                    f"{symbol} buy refused: max position size unknown (strategy not found or not active)"
                )
            if await self._positions.has_confirmed_mismatch(symbol):
                raise RiskLimitExceededError(
                    f"{symbol} buy refused: held quantity differs from the broker balance; see docs/runbook.md 4-1"
                )
            open_buys = await self._orders.open_buy_quantity(symbol)
            await self._risk_guard.check_position_size(held + open_buys + quantity, max_position_size)
            return

        # 보유 수량보다 많이 팔면 공매도가 되거나 브로커가 거부하므로 내보내지 않는다. 미체결 매도는 아직
        # 포지션에서 빠지지 않았을 뿐 이미 팔기로 한 수량이라, 빼지 않으면 같은 보유분을 두 번 판다.
        open_sells = await self._orders.open_sell_quantity(symbol)
        if quantity > held - open_sells:
            raise RiskLimitExceededError(
                f"{symbol} sell quantity {quantity} exceeds held quantity {held} minus open sells {open_sells}"
            )

    async def apply_broker_fill_update(
        self,
        order: Order,
        *,
        status: OrderStatus,
        filled_quantity: float,
        avg_fill_price: float | None,
    ) -> Order:
        """체결 확인 폴링(trading/tasks.py의 poll_pending_order_fills)이 새로 알아낸 체결
        정보를 기존 주문에 반영한다.

        place_order 응답이 접수 확인뿐인 브로커(KIS)는 submit_order() 안에서 포지션을
        갱신하지 못하므로, 이 메서드가 그 뒷단을 대신한다. order.filled_quantity에는
        지금까지 이미 반영된 누적 체결 수량이 들어있다 — 이번 조회로 알아낸
        filled_quantity와의 차이(신규 체결분)만 포지션/손익에 반영해서, 폴링 주기마다
        같은 체결을 중복 반영하지 않는다.

        누적 체결 수량은 줄어들 수 없다. 이미 반영한 수량보다 적게 조회되면 그 값은 저장하지 않는다.
        저장하면 다음 조회의 차이가 커져 같은 체결을 다시 더한다.
        - 아직 진행 중이라는 응답: 주문을 그대로 두고 다음 폴링이 다시 확인한다.
        - 끝났다는 응답: 어느 수량이 맞는지 알 수 없다. 기존 수량과 단가를 지키고 UNKNOWN으로 남겨 사람이 확인한다.
        """
        previously_filled = order.filled_quantity
        previous_avg_price = order.avg_fill_price
        if filled_quantity < previously_filled:
            logger.warning(
                "order %s: broker reported cumulative fill %s (%s) below the recorded %s; keeping the recorded fill",
                order.client_order_id, filled_quantity, status, previously_filled,
            )
            if status in (OrderStatus.PENDING, OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED):
                return order
            status = OrderStatus.UNKNOWN
            filled_quantity, avg_fill_price = previously_filled, previous_avg_price
        newly_filled = filled_quantity - previously_filled

        # 폴링이 겹쳐 돌면(이전 실행이 10초를 넘김 등) 두 작업이 같은 이전 filled_quantity를 읽고
        # 같은 신규 체결분을 두 번 반영할 수 있다. 주문 행을 조건부로 갱신해, 먼저 기록한 쪽만
        # 포지션/손익에 반영하고 나머지는 건너뛴다.
        # 주문 행 조건부 갱신과 포지션 갱신은 한 트랜잭션이다. 포지션을 쓰기 전에 프로세스가 죽으면
        # 주문 행 갱신도 사라져서, 다음 폴링이 같은 체결을 다시 보고 반영한다 (체결이 빠지지 않음).
        client_order_id, symbol = order.client_order_id, order.symbol
        settle = newly_filled > 0 and avg_fill_price is not None
        fill_price = 0.0
        realized_pnl = 0.0
        try:
            # 한도 확인(submit_order)이 "주문은 체결로 바뀌었는데 포지션은 아직"인 중간을 읽지 않게 한다.
            await self._uow.lock_symbol(symbol)
            claimed = await self._orders.record_fill_progress(
                order, status=status, filled_quantity=filled_quantity, avg_fill_price=avg_fill_price
            )
            if not claimed:
                await self._uow.commit()  # 바뀐 것은 없다. 트랜잭션만 닫는다.
                logger.info(
                    "fill update for order %s was already recorded by another poll; skipping settlement",
                    client_order_id,
                )
                return order
            if settle:
                fill_price = _incremental_fill_price(
                    previously_filled=previously_filled,
                    previous_avg_price=previous_avg_price,
                    filled_quantity=filled_quantity,
                    avg_fill_price=avg_fill_price,
                )
                realized_pnl = await self._stage_fill(order, filled_quantity=newly_filled, fill_price=fill_price)
            await self._uow.commit()
        except BaseException:
            await self._rollback_quietly()
            raise

        if settle:
            await self._after_fill_committed(
                order, filled_quantity=newly_filled, fill_price=fill_price, realized_pnl=realized_pnl
            )
        if status in (OrderStatus.REJECTED, OrderStatus.CANCELLED):
            await self._notify(f"order_{status.value}", order, f"체결 {filled_quantity:g}")
        elif status is OrderStatus.UNKNOWN:
            await self._notify("order_unknown", order, "증권사 조회 결과로 주문 상태를 정할 수 없어요. 주문 내역을 확인해 주세요")

        return order

    async def poll_and_apply_fill(self, order: Order) -> Order:
        """미체결 주문의 체결 여부를 브로커에 확인하고, 변화가 있으면 반영한다.
        trading/tasks.py의 poll_pending_order_fills가 미체결 주문마다 호출한다.
        변화가 없으면(아직 그대로 미체결) order를 그대로 반환한다.
        """
        result = await self._broker.get_order_fill_status(order.broker_order_id, ordered_at=order.created_at)
        if result.filled_quantity == order.filled_quantity and OrderStatus(result.status) == order.status:
            return order

        return await self.apply_broker_fill_update(
            order,
            status=OrderStatus(result.status),
            filled_quantity=result.filled_quantity,
            avg_fill_price=result.avg_fill_price,
        )

    async def _stage_fill(self, order: Order, *, filled_quantity: float, fill_price: float) -> float:
        """체결 수량만큼 포지션 변경을 트랜잭션에 올리고 실현손익을 돌려준다 (커밋은 호출부).
        submit_order()의 즉시 체결 처리와 apply_broker_fill_update()의 폴링 결과 처리가 공유한다.
        """
        return await self._apply_fill_to_position(
            trading_mode=order.trading_mode,
            asset_class=order.asset_class,
            symbol=order.symbol,
            side=order.side,
            filled_quantity=filled_quantity,
            fill_price=fill_price,
        )

    async def _after_fill_committed(
        self, order: Order, *, filled_quantity: float, fill_price: float, realized_pnl: float
    ) -> None:
        """커밋된 체결만 알리고, 매도 실현손익을 리스크 가드(일일 손실 한도)에 반영한다.

        일일 손익은 Redis라 DB 트랜잭션에 들어가지 않는다. 커밋 직후 이 사이에 프로세스가 죽으면
        그 체결의 손익은 일일 합계에서 빠진다 (알려진 한계 — docs/adr/0015 참고).
        """
        logger.info(
            "order %s fill recorded: %s @ %s",
            order.client_order_id, filled_quantity, fill_price,
            extra={
                "event": "order_fill_recorded",
                "client_order_id": order.client_order_id,
                "trading_mode": order.trading_mode,
                "symbol": order.symbol,
                "side": order.side,
                "filled_quantity": filled_quantity,
                "fill_price": fill_price,
                "realized_pnl": realized_pnl,
                "status": str(order.status),
            },
        )
        await self._metrics.incr("order_fills_total", mode=order.trading_mode, side=order.side)
        await self._notify("order_filled", order, f"체결 {filled_quantity:g} @ {fill_price:,.0f}")
        if order.side == "sell" and realized_pnl != 0.0:
            await self._risk_guard.record_fill_pnl(realized_pnl)

    async def _apply_fill_to_position(
        self,
        *,
        trading_mode: str,
        asset_class: str,
        symbol: str,
        side: str,
        filled_quantity: float,
        fill_price: float,
    ) -> float:
        """포지션을 갱신하고, 매도 체결이면 실현손익(원)을 반환한다 (매수는 0.0)."""
        signed_qty = filled_quantity if side == "buy" else -filled_quantity
        existing = await self._positions.get_by_symbol(symbol)

        if existing is None:
            if signed_qty <= 0:
                # 보유 포지션이 없는데 매도 체결 — 데이터 불일치. 감사 로그만 남기고 무시.
                logger.warning("sell fill with no existing position: %s", symbol)
                return 0.0
            position = Position(
                trading_mode=trading_mode,
                asset_class=asset_class,
                symbol=symbol,
                quantity=signed_qty,
                avg_entry_price=fill_price,
            )
            await self._positions.upsert(position)
            return 0.0

        realized_pnl = 0.0
        new_quantity = existing.quantity + signed_qty
        if side == "buy":
            # 가중평균 진입가 재계산
            total_cost = existing.avg_entry_price * existing.quantity + fill_price * filled_quantity
            existing.avg_entry_price = total_cost / new_quantity if new_quantity > 0 else fill_price
        else:
            # 매도는 진입가를 바꾸지 않는다 — 남은 수량 기준 평단가는 그대로 유지.
            realized_pnl = (fill_price - existing.avg_entry_price) * filled_quantity
        existing.quantity = new_quantity
        await self._positions.upsert(existing)
        return realized_pnl
