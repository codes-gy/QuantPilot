"""KIS 자격증명 선택이 broker.factory 한 곳에서만 일어나는지 (낮음: 자격증명 선택 분산).

토큰 갱신 task는 paper 모드에서도 live 키가 있으면 6시간마다 실전 토큰을 발급했다.
실제 KIS 호출은 하지 않는다 — KISAuth.refresh_token을 가짜로 바꾼다.
"""

import asyncio

import pytest

from app.core.config import TradingMode, get_settings
from app.features.broker import factory
from app.features.broker.base import AssetClass
from app.features.broker.kis import tasks as kis_tasks
from app.features.broker.kis.auth import KISAuth


@pytest.fixture
def both_keys(monkeypatch):
    settings = get_settings()
    for field, value in {
        "kis_paper_app_key": "paper-key", "kis_paper_app_secret": "paper-secret",
        "kis_paper_base_url": "https://paper.invalid", "kis_paper_account_no": "11111111-01",
        "kis_live_app_key": "live-key", "kis_live_app_secret": "live-secret",
        "kis_live_base_url": "https://live.invalid", "kis_live_account_no": "22222222-01",
    }.items():
        monkeypatch.setattr(settings, field, value)
    return settings


@pytest.fixture
def refreshed(monkeypatch) -> list[str]:
    calls: list[str] = []

    async def fake_refresh(self: KISAuth) -> str:
        calls.append(self._mode_key)
        return "token"

    monkeypatch.setattr(KISAuth, "refresh_token", fake_refresh)
    monkeypatch.setattr(kis_tasks, "run_async", asyncio.run)
    return calls


def test_token_refresh_in_paper_mode_never_issues_live_token(both_keys, refreshed, monkeypatch):
    monkeypatch.setattr(both_keys, "trading_mode", TradingMode.PAPER)
    kis_tasks.refresh_kis_token()
    assert refreshed == ["paper"]


def test_token_refresh_in_live_mode_refreshes_live_only(both_keys, refreshed, monkeypatch):
    monkeypatch.setattr(both_keys, "trading_mode", TradingMode.LIVE)
    kis_tasks.refresh_kis_token()
    assert refreshed == ["live"]


@pytest.mark.parametrize("mode, expected_key", [(TradingMode.PAPER, "paper-key"), (TradingMode.LIVE, "live-key")])
def test_kis_adapter_gets_credentials_from_factory(both_keys, monkeypatch, mode, expected_key):
    monkeypatch.setattr(both_keys, "trading_mode", mode)
    adapter = factory.get_broker_adapter(AssetClass.KR_STOCK)
    assert adapter._creds.app_key == expected_key
    assert adapter._live is (mode is TradingMode.LIVE)


def test_kis_adapter_does_not_read_trading_credentials_itself():
    """어댑터가 스스로 KIS_LIVE_*/KIS_PAPER_*를 고르지 못하게, 자격증명은 생성자로만 받는다."""
    import inspect

    from app.features.broker.kis import client

    source = inspect.getsource(client.KISBrokerAdapter.__init__)
    assert "kis_live_" not in source and "kis_paper_" not in source
