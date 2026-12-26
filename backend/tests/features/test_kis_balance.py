"""KISBrokerAdapter.get_balance 테스트. 실제 KIS 서버 대신 httpx.MockTransport로 응답을 흉내 낸다.

잔고 대조는 응답에 없는 종목을 "증권사에 없음"으로 읽으므로, 다음 쪽이나 깨진 응답을 빈 잔고로 읽으면 안 된다.
"""

import httpx
import pytest

from app.core.exceptions import BrokerAPIError
from tests.features.test_kis_fill_status import _adapter as _base_adapter


def _adapter(*responses: httpx.Response, seen: list | None = None):
    adapter = _base_adapter([])
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append((request.headers.get("tr_cont"), request.url.params["CTX_AREA_NK100"]))
        return queue.pop(0) if len(queue) > 1 else queue[0]

    adapter._http = httpx.AsyncClient(base_url="https://kis.test", transport=httpx.MockTransport(handler))
    return adapter


def _page(*holdings, tr_cont="", nk=""):
    rows = [{"pdno": symbol, "hldg_qty": qty} for symbol, qty in holdings]
    return httpx.Response(200, headers={"tr_cont": tr_cont}, json={
        "rt_cd": "0", "output1": rows, "output2": [{"dnca_tot_amt": "1000"}],
        "ctx_area_fk100": "F", "ctx_area_nk100": nk,
    })


async def test_reads_every_page():
    seen: list = []
    adapter = _adapter(
        _page(("005930", "10"), tr_cont="F", nk="K1"), _page(("000660", "3"), ("035720", "0"), tr_cont="D"), seen=seen
    )
    balance = await adapter.get_balance()
    assert balance.positions == {"005930": 10, "000660": 3}
    assert balance.cash == 1000
    assert seen == [(None, ""), ("N", "K1")]


async def test_empty_account_is_an_empty_balance():
    assert (await _adapter(_page()).get_balance()).positions == {}


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"rt_cd": "0"}),
        httpx.Response(200, text="<html>"),
        httpx.Response(500, json={"rt_cd": "1", "msg1": "error"}),
        _page(("005930", "10"), tr_cont="M", nk="LOOP"),  # 다음 쪽 표시가 끝나지 않음
    ],
)
async def test_unreadable_balance_is_an_error_not_an_empty_account(response):
    with pytest.raises(BrokerAPIError):
        await _adapter(response).get_balance()
