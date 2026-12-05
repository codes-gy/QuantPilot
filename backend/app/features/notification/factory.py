"""활성 알림 채널을 조립하는 단일 진입점.

새 채널(이메일, 텔레그램 등)을 추가할 때는 이 리스트에 어댑터 인스턴스를
추가하기만 하면 되고, 호출부(risk.guard, trading.tasks 등)는 수정할 필요가 없다.
"""

from app.features.notification.redis_channel import RedisPubSubChannel
from app.features.notification.service import NotificationService


def get_notification_service() -> NotificationService:
    # 워커·러너·API 어느 프로세스에서 호출해도 Redis로 발행하고, API 프로세스의 릴레이가
    # 앱 WebSocket(app.ws.manager.ws_manager)으로 전달한다 (main.py의 lifespan).
    return NotificationService(channels=[RedisPubSubChannel()])
