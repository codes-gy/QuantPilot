"""모의/실전, 주식/코인 조합에 맞는 어댑터를 조립하는 단일 진입점.

TRADING_MODE(paper/live) 스위치는 반드시 이 팩토리에서만 분기한다 — 다른 어디에서도
KIS_LIVE_* / KIS_PAPER_* 자격증명을 직접 선택하지 않도록 강제해 실수로 실전 주문이
나가는 사고를 막는다.
"""

from app.core.config import TradingMode, get_settings
from app.features.broker.base import AssetClass, BrokerAdapter, MarketDataAdapter
from app.features.broker.kis.auth import KISAuth, KISCredentials
from app.features.broker.kis.client import KISBrokerAdapter
from app.features.broker.kis.ws_client import KISMarketDataAdapter
from app.features.broker.upbit.client import UpbitBrokerAdapter
from app.features.broker.upbit.paper import UpbitPaperBrokerAdapter
from app.features.broker.upbit.ws_client import UpbitMarketDataAdapter
from app.features.market_data.factory import get_price_cache


def kis_credentials(live: bool) -> KISCredentials:
    """KIS_LIVE_* / KIS_PAPER_* 중 하나를 고르는 유일한 함수. KIS 어댑터와 토큰 갱신 task는
    자격증명을 스스로 고르지 않고 여기서 받는다.
    """
    settings = get_settings()
    return KISCredentials(
        app_key=settings.kis_live_app_key if live else settings.kis_paper_app_key,
        app_secret=settings.kis_live_app_secret if live else settings.kis_paper_app_secret,
        base_url=settings.kis_live_base_url if live else settings.kis_paper_base_url,
        account_no=settings.kis_live_account_no if live else settings.kis_paper_account_no,
    )


def is_live_mode() -> bool:
    return get_settings().trading_mode is TradingMode.LIVE


def get_broker_adapter(asset_class: AssetClass) -> BrokerAdapter:
    is_live = is_live_mode()

    if asset_class is AssetClass.KR_STOCK:
        return KISBrokerAdapter(live=is_live, credentials=kis_credentials(is_live))
    if asset_class is AssetClass.CRYPTO:
        if is_live:
            return UpbitBrokerAdapter(live=True)
        # Upbit에는 모의투자 서버가 없다 — paper 모드는 시세 캐시로 체결을 흉내 내는 어댑터를 쓴다.
        # (실제 어댑터는 현재가 조회용으로만 넘기고, 주문은 live=False라 호출돼도 막힌다.)
        return UpbitPaperBrokerAdapter(price_cache=get_price_cache(), quotes=UpbitBrokerAdapter(live=False))
    raise ValueError(f"unsupported asset class: {asset_class}")


def get_market_data_adapter(asset_class: AssetClass) -> MarketDataAdapter:
    settings = get_settings()
    is_live = is_live_mode()

    if asset_class is AssetClass.KR_STOCK:
        auth = KISAuth(kis_credentials(is_live), mode_key="live" if is_live else "paper")
        ws_url = settings.kis_live_ws_url if is_live else settings.kis_paper_ws_url
        return KISMarketDataAdapter(auth=auth, ws_url=ws_url)
    if asset_class is AssetClass.CRYPTO:
        return UpbitMarketDataAdapter()
    raise ValueError(f"unsupported asset class: {asset_class}")
