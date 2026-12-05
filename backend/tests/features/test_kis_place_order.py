"""KISBrokerAdapter.place_order 오류 분류 테스트.

주문 요청이 KIS에 닿았는지 알 수 없는 오류(응답 대기 중 타임아웃, 해석할 수 없는 응답)는
BrokerOrderStateUnknownError로, 확실히 접수되지 않은 오류(연결 실패, KIS가 rt_cd로 거부)는
BrokerAPIError로 구분해야 한다. 앞의 것을 재전송하면 같은 주문이 두 번 나갈 수 있다.
"""

import httpx
import pytest

from app.core.exceptions import BrokerAPIError, BrokerOrderStateUnknownError
from app.features.broker.base import OrderRequest
from app.features.broker.kis.auth import KISCredentials
from app.features.broker.kis.client import KISBrokerAdapter

_ORDER = OrderRequest(symbol="005930", side="buy", order_type="market", quantity=1, client_order_id="cid-1")


_CREDS = KISCredentials(app_key="k", app_secret="s", base_url="https://kis.test", account_no="12345678-01")


def _adapter(handler) -> KISBrokerAdapter:
    adapter = KISBrokerAdapter(live=True, credentials=_CREDS)
    adapter._http = httpx.AsyncClient(base_url="https://kis.test", transport=httpx.MockTransport(handler))

    async def fake_headers(tr_id: str) -> dict:
        return {"tr_id": tr_id}

    adapter._headers = fake_headers
    return adapter


async def test_accepted_order_returns_broker_order_id():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"rt_cd": "0", "msg1": "주문 전송 완료", "output": {"KRX_FWDG_ORD_ORGNO": "91252", "ODNO": "0000117057"}}
        )

    result = await _adapter(handler).place_order(_ORDER)
    assert (result.broker_order_id, result.status) == ("91252:0000117057", "accepted")


async def test_explicit_kis_rejection_is_broker_api_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"rt_cd": "1", "msg1": "주문가능금액을 초과 했습니다"})

    with pytest.raises(BrokerAPIError):
        await _adapter(handler).place_order(_ORDER)


async def test_connect_error_is_broker_api_error_because_nothing_was_sent():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(BrokerAPIError):
        await _adapter(handler).place_order(_ORDER)


async def test_token_failure_is_broker_api_error_because_nothing_was_sent():
    adapter = _adapter(lambda request: httpx.Response(200, json={"rt_cd": "0"}))

    async def failing_headers(tr_id: str) -> dict:
        raise httpx.ConnectTimeout("token endpoint timeout")

    adapter._headers = failing_headers
    with pytest.raises(BrokerAPIError) as exc_info:
        await adapter.place_order(_ORDER)
    assert not isinstance(exc_info.value, BrokerOrderStateUnknownError)


@pytest.mark.parametrize(
    "exc_type", [httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteTimeout]
)
async def test_error_after_request_may_have_been_sent_is_unknown_state(exc_type):
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_type("no response", request=request)

    with pytest.raises(BrokerOrderStateUnknownError):
        await _adapter(handler).place_order(_ORDER)


@pytest.mark.parametrize("status", [200, 502])
async def test_unparseable_response_is_unknown_state(status):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="<html>Bad Gateway</html>")

    with pytest.raises(BrokerOrderStateUnknownError):
        await _adapter(handler).place_order(_ORDER)


async def test_success_without_order_number_is_unknown_state():
    """rt_cd=0(접수)인데 주문번호가 없으면 체결 확인을 할 수 없다 — 사람이 확인해야 한다."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"rt_cd": "0", "output": {}})

    with pytest.raises(BrokerOrderStateUnknownError):
        await _adapter(handler).place_order(_ORDER)
