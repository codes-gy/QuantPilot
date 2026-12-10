from app.celery_app import celery_app
from app.core.async_runner import run_async
from app.core.exceptions import BrokerAPIError
from app.core.logging import get_logger
from app.features.broker.factory import is_live_mode, kis_credentials
from app.features.broker.kis.auth import KISAuth

logger = get_logger(__name__)


@celery_app.task
def refresh_kis_token() -> None:
    """현재 TRADING_MODE의 KIS 토큰만 갱신해 Redis 캐시를 채워둔다 (celery-beat, 6시간마다).

    예전에는 paper/live 토큰을 모두 갱신해서, paper 모드에서도 live 키가 있으면 실전 토큰을
    발급했다. 자격증명 선택은 broker.factory.kis_credentials() 한 곳에서만 한다.
    """
    live = is_live_mode()
    mode_key = "live" if live else "paper"
    creds = kis_credentials(live)
    if not creds.app_key:
        return  # 해당 모드 자격증명 미설정 시 skip

    try:
        run_async(KISAuth(creds, mode_key).refresh_token())
    except BrokerAPIError:
        logger.exception("KIS token refresh failed (%s)", mode_key)
