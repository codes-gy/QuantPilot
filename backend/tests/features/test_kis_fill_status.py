"""KISBrokerAdapter.get_order_fill_status 상태 해석 테스트 (M4).

실제 KIS 서버 대신 httpx.MockTransport로 inquire-daily-ccld 응답을 흉내 낸다. 거부·취소·
당일 만료된 주문이 계속 accepted로 남아 그 종목 매매를 막는 문제를 다룬다.
"""

from datetime import date, datetime

import httpx
import pytest

from app.features.broker.kis import client as kis_client
from app.features.broker.kis.auth import KISCredentials
from app.features.broker.kis.client import KISBrokerAdapter
from app.features.risk.guard import RiskGuard
from app.features.trading.facade import OrderExecutionFacade
from app.features.trading.models import Order, OrderStatus
from tests.features.test_order_execution_facade import InMemoryOrderRepository, InMemoryPositionRepository, InMemoryUnitOfWork

TODAY = date(2026, 12, 7)  # 월요일
# 주문 시각은 UTC naive로 저장된다 (Order.created_at default=datetime.utcnow).
ORDERED_TODAY_UTC = datetime(2026, 12, 7, 0, 30)  # KST 09:30
ORDERED_LAST_FRIDAY_UTC = datetime(2026, 12, 4, 0, 30)  # KST 금요일 09:30


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(kis_client, "_kst_today", lambda: TODAY)


_CREDS = KISCredentials(app_key="k", app_secret="s", base_url="https://kis.test", account_no="12345678-01")


def _row(**overrides) -> dict:
    row = {
        "ord_dt": "20261207", "ord_gno_brno": "91252", "odno": "0000117057", "pdno": "005930",
        "ord_qty": "10", "tot_ccld_qty": "0", "avg_prvs": "0", "tot_ccld_amt": "0",
        "cncl_yn": "N", "cncl_cfrm_qty": "0", "rmn_qty": "10", "rjct_qty": "0",
    }
    row.update(overrides)
    return row


def _adapter(rows: list[dict], seen: dict | None = None) -> KISBrokerAdapter:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.update(request.url.params)
        return httpx.Response(200, json={"rt_cd": "0", "msg1": "조회 완료", "output1": rows})

    adapter = KISBrokerAdapter(live=False, credentials=_CREDS)
    adapter._http = httpx.AsyncClient(base_url="https://kis.test", transport=httpx.MockTransport(handler))

    async def fake_headers(tr_id: str) -> dict:
        return {"tr_id": tr_id}

    adapter._headers = fake_headers
    return adapter


async def test_queries_the_order_date_not_today():
    seen: dict = {}
    await _adapter([_row(ord_dt="20261204")], seen).get_order_fill_status(
        "91252:0000117057", ordered_at=ORDERED_LAST_FRIDAY_UTC
    )
    assert (seen["INQR_STRT_DT"], seen["INQR_END_DT"]) == ("20261204", "20261204")


async def test_open_order_today_stays_accepted():
    result = await _adapter([_row()]).get_order_fill_status("91252:0000117057", ordered_at=ORDERED_TODAY_UTC)
    assert result.status == "accepted"


async def test_rejected_order_is_rejected():
    result = await _adapter([_row(rjct_qty="10", rmn_qty="0")]).get_order_fill_status(
        "91252:0000117057", ordered_at=ORDERED_TODAY_UTC
    )
    assert result.status == "rejected"


async def test_cancelled_order_is_cancelled_and_keeps_partial_fill():
    result = await _adapter(
        [_row(tot_ccld_qty="4", avg_prvs="70000", tot_ccld_amt="280000", cncl_yn="Y", cncl_cfrm_qty="6", rmn_qty="0")]
    ).get_order_fill_status("91252:0000117057", ordered_at=ORDERED_TODAY_UTC)
    assert (result.status, result.filled_quantity, result.avg_fill_price) == ("cancelled", 4, 70000)


async def test_unfilled_order_from_previous_session_is_expired_as_cancelled():
    """국내 주식 주문은 당일에만 유효하다 — 지난 거래일의 미체결 잔량은 더 이상 체결되지 않는다."""
    result = await _adapter([_row(ord_dt="20261204")]).get_order_fill_status(
        "91252:0000117057", ordered_at=ORDERED_LAST_FRIDAY_UTC
    )
    assert result.status == "cancelled"


async def test_partially_filled_order_from_previous_session_keeps_fill_and_closes():
    result = await _adapter(
        [_row(ord_dt="20261204", tot_ccld_qty="3", avg_prvs="70000", rmn_qty="7")]
    ).get_order_fill_status("91252:0000117057", ordered_at=ORDERED_LAST_FRIDAY_UTC)
    assert (result.status, result.filled_quantity) == ("cancelled", 3)


async def test_order_missing_from_previous_session_query_needs_a_human():
    """지난 날짜로 조회했는데도 주문이 없으면 상태를 추측하지 않는다 (체결됐을 수도 있다)."""
    result = await _adapter([]).get_order_fill_status("91252:0000117057", ordered_at=ORDERED_LAST_FRIDAY_UTC)
    assert result.status == "unknown"


async def test_order_missing_today_stays_accepted():
    result = await _adapter([]).get_order_fill_status("91252:0000117057", ordered_at=ORDERED_TODAY_UTC)
    assert result.status == "accepted"


async def test_fill_without_average_price_is_not_finalized():
    """평균 단가 없이 최종 상태로 기록하면 포지션에 영영 반영되지 않는다 — 다음 폴링을 기다린다."""
    result = await _adapter([_row(ord_dt="20261204", tot_ccld_qty="3", avg_prvs="", tot_ccld_amt="")]).get_order_fill_status(
        "91252:0000117057", ordered_at=ORDERED_LAST_FRIDAY_UTC
    )
    assert result.status == "accepted"
    assert result.filled_quantity == 0


async def test_rejected_kis_order_releases_the_symbol_for_new_signals(kill_switch):
    """수정 전: 거부된 주문이 accepted로 남아 has_open_order가 그 종목 신규 신호를 계속 막았다."""
    orders, positions = InMemoryOrderRepository(), InMemoryPositionRepository()
    order = await orders.add(
        Order(client_order_id="cid-kis", asset_class="kr_stock", symbol="005930", side="buy", order_type="market",
              quantity=10, status=OrderStatus.ACCEPTED, filled_quantity=0.0, trading_mode="paper",
              broker_order_id="91252:0000117057", created_at=ORDERED_TODAY_UTC)
    )
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), 
        orders=orders, positions=positions, risk_guard=RiskGuard(kill_switch=kill_switch),
        broker=_adapter([_row(rjct_qty="10", rmn_qty="0")]),
    )
    updated = await facade.poll_and_apply_fill(order)
    assert updated.status == OrderStatus.REJECTED
    assert await orders.list_pending() == []


async def test_other_order_in_the_response_is_never_used_for_this_order():
    """응답에 우리 주문번호가 없으면 다른 주문 행(rows[0])을 가져다 쓰지 않는다.

    수정 전: 일치하는 odno가 없으면 첫 행을 썼다 — 다른 주문의 체결 수량·단가가 이 주문의
    포지션·손익으로 반영될 수 있었다. 지난 거래일이면 unknown(사람 확인), 당일이면 accepted 유지.
    """
    other = _row(ord_dt="20261204", odno="0000999999", tot_ccld_qty="10", avg_prvs="71000", rmn_qty="0")
    previous = await _adapter([other]).get_order_fill_status("91252:0000117057", ordered_at=ORDERED_LAST_FRIDAY_UTC)
    assert (previous.status, previous.filled_quantity) == ("unknown", 0)

    today = await _adapter([_row(odno="0000999999", tot_ccld_qty="10", avg_prvs="71000", rmn_qty="0")]).get_order_fill_status(
        "91252:0000117057", ordered_at=ORDERED_TODAY_UTC
    )
    assert (today.status, today.filled_quantity) == ("accepted", 0)


async def test_order_number_matches_without_leading_zeros():
    """주문번호 앞자리 0 표기가 달라도 같은 주문으로 본다."""
    result = await _adapter([_row(odno="117057", tot_ccld_qty="10", avg_prvs="70000", rmn_qty="0")]).get_order_fill_status(
        "91252:0000117057", ordered_at=ORDERED_TODAY_UTC
    )
    assert (result.status, result.filled_quantity) == ("filled", 10)
