"""UpbitBrokerAdapter / UpbitMarketDataAdapter 단위 테스트.

실제 Upbit 서버 대신 httpx.MockTransport로 응답을 흉내 낸다 — 네트워크 호출이나
실제 주문은 일어나지 않는다.
"""

import hashlib
import json
from urllib.parse import unquote, urlencode

import httpx
import jwt
import pytest

from app.core.exceptions import (
    BrokerAPIError,
    BrokerOrderStateUnknownError,
    RiskLimitExceededError,
    SymbolNotFoundError,
)
from app.features.broker.base import OrderRequest
from app.features.broker.upbit.client import UPBIT_BASE_URL, UpbitBrokerAdapter, _fmt_number
from app.features.broker.upbit.ws_client import UpbitMarketDataAdapter

ACCESS = "test-access-key"
SECRET = "test-secret-key"


def _adapter(handler, live: bool = True) -> UpbitBrokerAdapter:
    http = httpx.AsyncClient(base_url=UPBIT_BASE_URL, transport=httpx.MockTransport(handler))
    adapter = UpbitBrokerAdapter(live=live, http=http)
    adapter._access_key = ACCESS
    adapter._secret_key = SECRET
    return adapter


def _claims(request: httpx.Request) -> dict:
    token = request.headers["Authorization"].removeprefix("Bearer ")
    return jwt.decode(token, SECRET, algorithms=["HS256"])


def _order(**overrides) -> dict:
    base = {
        "uuid": "u-1",
        "side": "bid",
        "ord_type": "price",
        "state": "wait",
        "executed_volume": "0",
        "paid_fee": "0",
        "trades": [],
    }
    base.update(overrides)
    return base


async def test_market_buy_sends_krw_amount_with_signed_query_hash():
    sent: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/ticker":
            return httpx.Response(200, json=[{"market": "KRW-BTC", "trade_price": 100000}])
        sent["body"] = json.loads(request.content)
        sent["claims"] = _claims(request)
        return httpx.Response(201, json=_order())

    result = await _adapter(handler).place_order(
        OrderRequest(symbol="KRW-BTC", side="buy", order_type="market", quantity=0.1, client_order_id="cid-1")
    )

    body = sent["body"]
    assert body == {
        "market": "KRW-BTC",
        "side": "bid",
        "ord_type": "price",
        "price": "10000",
        "identifier": "cid-1",
    }
    expected_hash = hashlib.sha512(unquote(urlencode(body)).encode()).hexdigest()
    assert sent["claims"]["access_key"] == ACCESS
    assert sent["claims"]["query_hash"] == expected_hash
    assert result.status == "accepted"
    assert result.broker_order_id == "u-1"


async def test_market_sell_sends_volume():
    sent: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/ticker":
            return httpx.Response(200, json=[{"trade_price": 100000}])
        sent["body"] = json.loads(request.content)
        return httpx.Response(201, json=_order(side="ask", ord_type="market"))

    await _adapter(handler).place_order(
        OrderRequest(symbol="KRW-BTC", side="sell", order_type="market", quantity=0.06)
    )
    assert sent["body"]["ord_type"] == "market"
    assert sent["body"]["volume"] == "0.06"
    assert "price" not in sent["body"]


async def test_order_below_minimum_is_rejected_without_posting():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/ticker":
            return httpx.Response(200, json=[{"trade_price": 100000}])
        raise AssertionError("최소 금액 미만 주문은 전송되면 안 된다")

    with pytest.raises(RiskLimitExceededError):
        await _adapter(handler).place_order(
            OrderRequest(symbol="KRW-BTC", side="buy", order_type="market", quantity=0.01)
        )


async def test_non_krw_market_is_rejected():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("요청이 나가면 안 된다")

    with pytest.raises(RiskLimitExceededError):
        await _adapter(handler).place_order(
            OrderRequest(symbol="BTC-ETH", side="buy", order_type="limit", quantity=1, price=0.05)
        )


async def test_paper_mode_never_calls_upbit():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("paper 모드에서 Upbit 호출 금지")

    with pytest.raises(NotImplementedError):
        await _adapter(handler, live=False).place_order(
            OrderRequest(symbol="KRW-BTC", side="buy", order_type="market", quantity=1)
        )


async def test_retry_with_same_identifier_returns_existing_order():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/v1/ticker":
            return httpx.Response(200, json=[{"trade_price": 100000}])
        if request.method == "POST":
            return httpx.Response(400, json={"error": {"name": "duplicate_identifier", "message": "dup"}})
        assert request.url.params["identifier"] == "cid-1"
        return httpx.Response(200, json=_order(uuid="u-existing"))

    result = await _adapter(handler).place_order(
        OrderRequest(symbol="KRW-BTC", side="buy", order_type="market", quantity=0.1, client_order_id="cid-1")
    )
    assert result.broker_order_id == "u-existing"
    assert calls.count("POST /v1/orders") == 1


async def test_api_error_raises_broker_error():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/ticker":
            return httpx.Response(200, json=[{"trade_price": 100000}])
        if request.method == "POST":
            return httpx.Response(400, json={"error": {"name": "insufficient_funds_bid", "message": "잔고 부족"}})
        return httpx.Response(404, json={"error": {"name": "order_not_found"}})

    with pytest.raises(BrokerAPIError, match="insufficient_funds_bid"):
        await _adapter(handler).place_order(
            OrderRequest(symbol="KRW-BTC", side="buy", order_type="market", quantity=0.1, client_order_id="c")
        )


def test_market_buy_ending_in_cancel_state_counts_as_filled_with_fee_in_price():
    result = UpbitBrokerAdapter._to_result(
        _order(
            state="cancel",
            executed_volume="0.1",
            paid_fee="5",
            trades=[{"volume": "0.1", "funds": "10000"}],
        )
    )
    assert result.status == "filled"
    assert result.filled_quantity == pytest.approx(0.1)
    assert result.avg_fill_price == pytest.approx(100050)  # (10000 + 5) / 0.1


def test_sell_fill_price_is_net_of_fee():
    result = UpbitBrokerAdapter._to_result(
        _order(
            side="ask",
            ord_type="market",
            state="done",
            executed_volume="0.1",
            paid_fee="5",
            trades=[{"volume": "0.1", "funds": "10000"}],
        )
    )
    assert result.avg_fill_price == pytest.approx(99950)  # (10000 - 5) / 0.1


def test_executed_without_trades_stays_accepted_for_polling():
    result = UpbitBrokerAdapter._to_result(_order(state="done", executed_volume="0.1", trades=[]))
    assert result.status == "accepted"
    assert result.filled_quantity == 0.0


def test_partially_filled_limit_order_cancelled():
    result = UpbitBrokerAdapter._to_result(
        _order(
            ord_type="limit",
            state="cancel",
            executed_volume="0.05",
            trades=[{"volume": "0.05", "funds": "5000"}],
        )
    )
    assert result.status == "cancelled"
    assert result.filled_quantity == pytest.approx(0.05)


async def test_balance_maps_krw_markets():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {"currency": "KRW", "balance": "55.6", "unit_currency": "KRW"},
                {"currency": "BTC", "balance": "0.001", "unit_currency": "KRW"},
                {"currency": "ETH", "balance": "0", "unit_currency": "KRW"},
                {"currency": "XRP", "balance": "2", "locked": "3", "unit_currency": "KRW"},
                {"currency": "SOL", "balance": "0", "locked": "1.5", "unit_currency": "KRW"},
            ],
        )

    balance = await _adapter(handler).get_balance()
    assert balance.cash == pytest.approx(55.6)
    # 매도 주문에 묶인 수량(locked)도 아직 보유 중이다
    assert balance.positions == {"KRW-BTC": 0.001, "KRW-XRP": 5, "KRW-SOL": 1.5}


def test_fmt_number_never_uses_exponent():
    assert _fmt_number(0.00001) == "0.00001"
    assert _fmt_number(270.58301486) == "270.58301486"
    assert _fmt_number(10.0) == "10"


def test_ws_parses_binary_trade_frame():
    raw = json.dumps(
        {"type": "trade", "code": "KRW-BTC", "trade_price": 100000.0, "trade_volume": 0.5, "trade_timestamp": 1700000000000}
    ).encode()
    tick = UpbitMarketDataAdapter.parse_message(raw)
    assert tick is not None
    assert (tick.symbol, tick.price, tick.volume, tick.timestamp) == ("KRW-BTC", 100000.0, 0.5, 1700000000.0)


def test_ws_ignores_status_and_raises_on_error():
    assert UpbitMarketDataAdapter.parse_message(b'{"status":"UP"}') is None
    with pytest.raises(BrokerAPIError):
        UpbitMarketDataAdapter.parse_message(b'{"error":{"name":"INVALID_PARAM"}}')


async def test_quote_returns_price_name_and_change_rate():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/ticker":
            assert "Authorization" not in request.headers  # 공개 API
            return httpx.Response(200, json=[{"trade_price": 104749000.0, "signed_change_rate": -0.0123}])
        return httpx.Response(200, json=[{"market": "KRW-BTC", "korean_name": "비트코인"}])

    quote = await _adapter(handler, live=False).get_quote("KRW-BTC")  # paper 모드에서도 조회 가능
    assert (quote.symbol, quote.price, quote.name, quote.change_rate) == ("KRW-BTC", 104749000.0, "비트코인", -1.23)


async def test_quote_unknown_market_raises_not_found():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"name": "404", "message": "Code not found"}})

    with pytest.raises(SymbolNotFoundError):
        await _adapter(handler).get_quote("KRW-NOPE")


async def test_quote_still_returns_price_when_name_lookup_fails():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/ticker":
            return httpx.Response(200, json=[{"trade_price": 3048000.0, "signed_change_rate": 0.01}])
        return httpx.Response(500, text="oops")

    quote = await _adapter(handler).get_quote("KRW-ETH")
    assert quote.price == 3048000.0
    assert quote.name is None


# --- 주문 전송 결과 분류 (ADR 0009, 0019) ---


def _order_flow(post, lookup=None, ticker=None, calls=None):
    """시장가 매수 한 건의 ticker, 주문 전송, identifier 조회 응답을 차례로 흉내 낸다. 예외를 주면 던진다."""

    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/v1/ticker":
            outcome = ticker or httpx.Response(200, json=[{"trade_price": 100000}])
        elif request.method == "POST":
            outcome = post
        else:
            assert request.url.params["identifier"] == "cid-1"
            outcome = lookup
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return _adapter(handler)


async def _buy(adapter):
    return await adapter.place_order(
        OrderRequest(symbol="KRW-BTC", side="buy", order_type="market", quantity=0.1, client_order_id="cid-1")
    )


NOT_FOUND = httpx.Response(404, json={"error": {"name": "order_not_found"}})


@pytest.mark.parametrize(
    "lookup",
    [
        httpx.Response(500, text="oops"),
        httpx.Response(429, json={"error": {"name": "too_many_requests"}}),
        httpx.Response(401, json={"error": {"name": "jwt_verification"}}),
        httpx.Response(200, text="<html>"),
        httpx.ReadTimeout("lookup timed out"),
        httpx.ConnectError("lookup refused"),
    ],
)
async def test_server_error_with_failed_lookup_is_unknown(lookup):
    """수정 전: BrokerAPIError로 올라가 거절로 기록되고 같은 종목을 다시 살 수 있었다."""
    with pytest.raises(BrokerOrderStateUnknownError):
        await _buy(_order_flow(httpx.Response(500, text="oops"), lookup))


@pytest.mark.parametrize("code", [500, 503])
async def test_server_error_with_order_absent_is_a_definite_failure(code):
    with pytest.raises(BrokerAPIError):
        await _buy(_order_flow(httpx.Response(code, text="oops"), NOT_FOUND))


async def test_server_error_with_order_present_returns_that_order():
    result = await _buy(_order_flow(httpx.Response(500, text="oops"), httpx.Response(200, json=_order(uuid="u-9"))))
    assert (result.broker_order_id, result.status) == ("u-9", "accepted")


@pytest.mark.parametrize(
    "post",
    [
        httpx.ReadTimeout("no response"),
        httpx.RemoteProtocolError("disconnected"),
        httpx.Response(502, text="bad gateway"),
        httpx.Response(504, text="gateway timeout"),
        httpx.Response(408, text="request timeout"),
        httpx.Response(201, text="<html>"),
        httpx.Response(201, json={"state": "wait"}),
        httpx.Response(400, json={"error": {"name": "duplicate_identifier"}}),
    ],
)
async def test_order_missing_right_after_an_unfinished_request_is_still_unknown(post):
    """처리가 끝났다는 응답을 못 받았거나 응답끼리 모순이면, 지금 조회에 없다고 해서 접수되지 않았다고 볼 수 없다."""
    with pytest.raises(BrokerOrderStateUnknownError):
        await _buy(_order_flow(post, NOT_FOUND))


async def test_order_found_after_read_timeout_is_used():
    result = await _buy(_order_flow(httpx.ReadTimeout("no response"), httpx.Response(200, json=_order(uuid="u-7"))))
    assert result.broker_order_id == "u-7"


@pytest.mark.parametrize("post", [httpx.ConnectError("refused"), httpx.ConnectTimeout("t"), httpx.PoolTimeout("t")])
async def test_connection_failure_means_not_sent(post):
    calls: list[str] = []
    with pytest.raises(BrokerAPIError):
        await _buy(_order_flow(post, calls=calls))
    assert "GET /v1/order" not in calls


async def test_explicit_refusal_does_not_depend_on_lookup():
    """잔고 부족처럼 Upbit이 거절 사유를 준 주문은 접수되지 않은 게 확실하다."""
    post = httpx.Response(400, json={"error": {"name": "insufficient_funds_bid", "message": "잔고 부족"}})
    with pytest.raises(BrokerAPIError, match="insufficient_funds_bid"):
        await _buy(_order_flow(post, httpx.Response(500, text="oops")))


@pytest.mark.parametrize(
    "ticker",
    [httpx.ReadTimeout("ticker timed out"), httpx.ConnectError("refused"), httpx.Response(200, json=[{}]),
     httpx.Response(500, text="oops")],
)
async def test_price_lookup_failure_before_sending_is_not_unknown(ticker):
    """수정 전: 현재가 조회가 시간 초과되면 보내지도 않은 주문이 unknown이 되어 종목이 막혔다."""
    calls: list[str] = []
    with pytest.raises(BrokerAPIError):
        await _buy(_order_flow(httpx.Response(201, json=_order()), ticker=ticker, calls=calls))
    assert calls == ["GET /v1/ticker"]
