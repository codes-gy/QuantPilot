"""Settings.assert_safe_to_start() (live 모드 기동 안전장치) 테스트.

TRADING_MODE=live인데 기본 시크릿 키나 빈 KIS 실전 자격증명으로 실수로
기동되는 것을 막기 위한 안전장치라, 이 검사 자체가 항상 정확히 동작해야 한다.
"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import Settings, TradingMode


def _base_kwargs(**overrides) -> dict:
    defaults = {
        "database_url": "postgresql+asyncpg://user:pass@localhost/db",
        "redis_url": "redis://localhost:6379/0",
        "celery_broker_url": "redis://localhost:6379/1",
        "celery_result_backend": "redis://localhost:6379/2",
    }
    defaults.update(overrides)
    return defaults


def test_paper_mode_skips_all_checks_even_with_default_secret() -> None:
    """개발 중에는 paper 모드로 자격증명 없이 기동되는 게 정상이어야 한다."""
    settings = Settings(trading_mode=TradingMode.PAPER, secret_key="change-me", **_base_kwargs())

    settings.assert_safe_to_start()  # 예외 없이 통과해야 한다


def test_live_mode_rejects_default_secret_key() -> None:
    settings = Settings(
        trading_mode=TradingMode.LIVE,
        secret_key="change-me",
        kis_live_app_key="key",
        kis_live_app_secret="secret",
        kis_live_account_no="12345678-01",
        kis_live_base_url="https://openapi.koreainvestment.com:9443",
        kis_live_ws_url="wss://ops.koreainvestment.com:21000",
        **_base_kwargs(),
    )

    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        settings.assert_safe_to_start()


def test_live_mode_rejects_missing_kis_credentials() -> None:
    settings = Settings(
        trading_mode=TradingMode.LIVE,
        secret_key="a-real-production-secret",
        # 로컬 .env에 실제 KIS 자격증명이 있어도 이 테스트가 영향받지 않도록 명시적으로 비워둔다.
        kis_live_app_key="",
        kis_live_app_secret="",
        kis_live_account_no="",
        kis_live_base_url="",
        kis_live_ws_url="",
        **_base_kwargs(),
    )

    with pytest.raises(RuntimeError, match="KIS_LIVE_APP_KEY"):
        settings.assert_safe_to_start()


def test_live_mode_starts_when_secret_and_credentials_are_all_set() -> None:
    settings = Settings(
        trading_mode=TradingMode.LIVE,
        secret_key="a-real-production-secret",
        kis_live_app_key="key",
        kis_live_app_secret="secret",
        kis_live_account_no="12345678-01",
        kis_live_base_url="https://openapi.koreainvestment.com:9443",
        kis_live_ws_url="wss://ops.koreainvestment.com:21000",
        **_base_kwargs(),
    )

    settings.assert_safe_to_start()  # 예외 없이 통과해야 한다


# --- 빈 값과 .env.example ---

ENV_EXAMPLE = Path(__file__).resolve().parents[3] / ".env.example"


@pytest.mark.parametrize("raw, expected", [("", None), ("  ", None), ("50000", 50_000.0)])
def test_blank_daily_loss_limit_means_disabled(monkeypatch, raw, expected) -> None:
    monkeypatch.setenv("DAILY_LOSS_LIMIT_KRW", raw)
    assert Settings(_env_file=None, **_base_kwargs()).daily_loss_limit_krw == expected


def test_non_numeric_daily_loss_limit_is_still_refused(monkeypatch) -> None:
    """잘못 적은 한도를 비활성으로 읽으면 안전장치가 조용히 꺼진다."""
    monkeypatch.setenv("DAILY_LOSS_LIMIT_KRW", "5만원")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **_base_kwargs())


@pytest.mark.skipif(not ENV_EXAMPLE.exists(), reason="backend만 마운트한 컨테이너에는 저장소 루트의 .env.example이 없다")
def test_env_example_starts_as_is(monkeypatch) -> None:
    """README대로 .env.example을 그대로 복사한 설정으로 기동할 수 있어야 한다."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)

    settings = Settings(_env_file=ENV_EXAMPLE, _env_file_encoding="utf-8")

    settings.assert_safe_to_start()
    assert settings.trading_mode is TradingMode.PAPER
    assert settings.daily_loss_limit_krw is None
