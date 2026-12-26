from enum import StrEnum
from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class TradingMode(StrEnum):
    PAPER = "paper"
    LIVE = "live"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "local"
    secret_key: str = "change-me"

    database_url: str
    redis_url: str

    celery_broker_url: str
    celery_result_backend: str

    # 실전/모의 전환 스위치. 기본값은 반드시 paper — live는 배포 설정에서만 명시적으로 켠다.
    trading_mode: TradingMode = TradingMode.PAPER
    kill_switch_default: bool = False

    # 오늘 실현손익이 이 금액(원)만큼 손실을 넘으면 kill switch를 자동으로 발동한다.
    # None이면 비활성화 (전략별 stop_loss_pct와는 별개의 계좌 전체 서킷브레이커).
    daily_loss_limit_krw: float | None = None

    @field_validator("daily_loss_limit_krw", mode="before")
    @classmethod
    def _blank_means_disabled(cls, value: object) -> object:
        # .env.example처럼 "DAILY_LOSS_LIMIT_KRW="로 비워 두면 빈 문자열이 들어온다.
        # 숫자가 아닌 값은 그대로 넘겨 검증에서 실패하게 한다 (오타로 한도가 꺼지면 안 된다).
        return None if isinstance(value, str) and not value.strip() else value

    kis_paper_app_key: str = ""
    kis_paper_app_secret: str = ""
    kis_paper_account_no: str = ""
    kis_paper_base_url: str = ""
    kis_paper_ws_url: str = ""

    kis_live_app_key: str = ""
    kis_live_app_secret: str = ""
    kis_live_account_no: str = ""
    kis_live_base_url: str = ""
    kis_live_ws_url: str = ""

    upbit_access_key: str = ""
    upbit_secret_key: str = ""

    # 브라우저(Flutter 웹)에서 API를 호출할 수 있는 출처. 기본값은 이 PC(localhost)의
    # 아무 포트나 허용 — 외부에 배포할 때는 실제 웹 주소만 허용하도록 바꿀 것.
    cors_allow_origin_regex: str = r"https?://(localhost|127\.0\.0\.1)(:\d+)?"

    # 시세 틱을 앱 WebSocket으로 보낼 때 종목당 최소 간격(초). 이 간격 안에 들어온 틱은 최신 것만 보낸다.
    price_relay_interval_seconds: float = 0.5

    @property
    def is_live_trading(self) -> bool:
        return self.trading_mode is TradingMode.LIVE

    def assert_safe_to_start(self) -> None:
        """실전(live) 모드로 기동하기 직전 마지막 안전 점검.

        기본 시크릿 키나 빈 KIS 실전 자격증명으로 실수로 라이브 모드가 켜지는 것을
        막기 위한 것이다. paper 모드에서는 아무 것도 검사하지 않는다 — 개발 중에는
        자격증명이 비어 있어도 정상적으로 기동되어야 하기 때문이다.
        """
        if not self.is_live_trading:
            return

        problems: list[str] = []
        if self.secret_key == "change-me":
            problems.append("SECRET_KEY가 기본값(change-me)입니다. 실전 배포용 값으로 반드시 교체하세요.")

        required_live_fields = {
            "KIS_LIVE_APP_KEY": self.kis_live_app_key,
            "KIS_LIVE_APP_SECRET": self.kis_live_app_secret,
            "KIS_LIVE_ACCOUNT_NO": self.kis_live_account_no,
            "KIS_LIVE_BASE_URL": self.kis_live_base_url,
            "KIS_LIVE_WS_URL": self.kis_live_ws_url,
        }
        missing = [name for name, value in required_live_fields.items() if not value]
        if missing:
            problems.append(f"TRADING_MODE=live인데 아래 환경변수가 비어 있습니다: {', '.join(missing)}")

        if problems:
            raise RuntimeError(
                "실전 매매 모드 기동을 거부합니다:\n- " + "\n- ".join(problems)
            )


@lru_cache
def get_settings() -> Settings:
    return Settings()
