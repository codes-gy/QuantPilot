"""paper 모드 코인 주문의 시뮬레이션 체결 경로 테스트 (M1).

Upbit에는 모의투자 서버가 없다. paper 모드에서 코인 전략이 신호를 내면 실제 Upbit 주문 API를
호출하지 않고, 시세 캐시의 최신가로 즉시 체결된 것처럼 처리해야 한다.
"""

import pytest

from app.core.config import TradingMode, get_settings
from app.core.exceptions import BrokerAPIError, RiskLimitExceededError
from app.features.broker.base import AssetClass, OrderRequest
from app.features.broker.factory import get_broker_adapter
from app.features.broker.upbit.client import UpbitBrokerAdapter
from app.features.broker.upbit.paper import PAPER_FEE_RATE, UpbitPaperBrokerAdapter
from app.features.risk.guard import RiskGuard
from app.features.trading.facade import OrderExecutionFacade
from app.features.trading.models import OrderStatus
from tests.features.test_order_execution_facade import InMemoryOrderRepository, InMemoryPositionRepository, InMemoryUnitOfWork


class FakePriceCache:
    def __init__(self, prices: dict[str, float]) -> None:
        self.prices = prices

    async def get_latest_price(self, asset_class: AssetClass, symbol: str) -> float | None:
        assert asset_class is AssetClass.CRYPTO
        return self.prices.get(symbol)


def _paper(prices: dict[str, float]) -> UpbitPaperBrokerAdapter:
    return UpbitPaperBrokerAdapter(price_cache=FakePriceCache(prices))


@pytest.fixture
def paper_mode(monkeypatch):
    monkeypatch.setattr(get_settings(), "trading_mode", TradingMode.PAPER)


@pytest.fixture
def live_mode(monkeypatch):
    monkeypatch.setattr(get_settings(), "trading_mode", TradingMode.LIVE)


def test_factory_returns_simulator_for_crypto_in_paper_mode(paper_mode):
    adapter = get_broker_adapter(AssetClass.CRYPTO)
    assert isinstance(adapter, UpbitPaperBrokerAdapter)


def test_factory_returns_real_upbit_adapter_only_in_live_mode(live_mode):
    adapter = get_broker_adapter(AssetClass.CRYPTO)
    assert isinstance(adapter, UpbitBrokerAdapter)
    assert not isinstance(adapter, UpbitPaperBrokerAdapter)


async def test_market_buy_fills_immediately_at_cached_price_plus_fee():
    adapter = _paper({"KRW-BTC": 100_000_000})
    result = await adapter.place_order(
        OrderRequest(symbol="KRW-BTC", side="buy", order_type="market", quantity=0.001, client_order_id="c1")
    )
    assert result.status == "filled"
    assert result.filled_quantity == 0.001
    assert result.avg_fill_price == pytest.approx(100_000_000 * (1 + PAPER_FEE_RATE))
    assert result.broker_order_id.startswith("paper-")


async def test_market_sell_fills_at_cached_price_minus_fee():
    adapter = _paper({"KRW-BTC": 100_000_000})
    result = await adapter.place_order(
        OrderRequest(symbol="KRW-BTC", side="sell", order_type="market", quantity=0.001)
    )
    assert result.avg_fill_price == pytest.approx(100_000_000 * (1 - PAPER_FEE_RATE))


async def test_no_recent_price_is_rejected_instead_of_guessing():
    adapter = _paper({})
    with pytest.raises(BrokerAPIError):
        await adapter.place_order(OrderRequest(symbol="KRW-BTC", side="buy", order_type="market", quantity=1))


async def test_below_upbit_minimum_order_is_rejected_like_live():
    adapter = _paper({"KRW-BTC": 1000})
    with pytest.raises(RiskLimitExceededError):
        await adapter.place_order(OrderRequest(symbol="KRW-BTC", side="buy", order_type="market", quantity=1))


async def test_non_marketable_limit_order_is_rejected():
    adapter = _paper({"KRW-BTC": 100_000})
    with pytest.raises(RiskLimitExceededError):
        await adapter.place_order(
            OrderRequest(symbol="KRW-BTC", side="buy", order_type="limit", quantity=1, price=90_000)
        )


async def test_paper_crypto_order_ends_filled_and_updates_position(kill_switch):
    """수정 전: paper 모드 코인 주문은 NotImplementedError -> REJECTED로 끝나 포지션이 생기지 않았다."""
    orders, positions = InMemoryOrderRepository(), InMemoryPositionRepository()
    facade = OrderExecutionFacade(uow=InMemoryUnitOfWork(), 
        orders=orders,
        positions=positions,
        risk_guard=RiskGuard(kill_switch=kill_switch),
        broker=_paper({"KRW-BTC": 100_000_000}),
    )
    order = await facade.submit_order(
        symbol="KRW-BTC", side="buy", asset_class="crypto", quantity=0.001, max_position_size=0.01,
        client_order_id="cid-paper",
    )
    assert order.status == OrderStatus.FILLED
    position = await positions.get_by_symbol("KRW-BTC")
    assert position is not None and position.quantity == 0.001
