from celery import Celery
from celery.schedules import crontab
from celery.signals import setup_logging

from app.core.config import get_settings
from app.core.logging import configure_logging

settings = get_settings()
# celery-worker(주문 실행)와 celery-beat는 app.main을 거치지 않으므로 여기서 직접 검사한다.
# strategy-runner도 trading.tasks를 통해 이 모듈을 import한다.
settings.assert_safe_to_start()



@setup_logging.connect
def _use_app_logging(**_: object) -> None:
    # Celery가 루트 로거를 자기 형식으로 바꾸지 않게 하고, API·러너와 같은 형식(LOG_FORMAT=json이면 JSON)을 쓴다.
    configure_logging()


celery_app = Celery(
    "quantpilot",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
    include=["app.features.trading.tasks", "app.features.broker.kis.tasks", "app.features.backtest.tasks"],
)

celery_app.conf.beat_schedule = {
    # KIS 접근토큰은 24시간 만료 — 여유를 두고 매 6시간마다 갱신
    "refresh-kis-token": {
        "task": "app.features.broker.kis.tasks.refresh_kis_token",
        "schedule": crontab(minute=0, hour="*/6"),
    },
    # KIS order-cash 응답은 접수 확인뿐이라 체결 여부를 별도로 확인해야 한다.
    # 전략 재평가 주기(30초)보다 짧게 잡아, 체결 확인이 다음 전략 판단에 늦지 않게 한다.
    "poll-pending-order-fills": {
        "task": "app.features.trading.tasks.poll_pending_order_fills",
        "schedule": 10.0,  # 초 단위
    },
    # 증권사 잔고와 앱 포지션 비교. 같은 차이가 두 번 이어지면 그 종목의 신규 매수를 막는다 (docs/adr/0020).
    # 워커가 밀려 다음 주기까지 못 돈 대조는 버린다.
    "reconcile-balances": {
        "task": "app.features.trading.tasks.reconcile_balances",
        "schedule": 300.0,
        "options": {"expires": 240},
    },
}
celery_app.conf.timezone = "Asia/Seoul"
