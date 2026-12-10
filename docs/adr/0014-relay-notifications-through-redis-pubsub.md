# 0014. 알림은 Redis Pub/Sub으로 발행하고 API 프로세스가 앱 WebSocket으로 릴레이한다

- 상태: 제안됨 (PR 리뷰 대기)
- 날짜: 2026-12-05

## 맥락

`NotificationService`의 유일한 채널 `AppWebSocketChannel`은 같은 프로세스의 `ws_manager`로 broadcast했다. 앱의 WebSocket
연결은 API 프로세스에만 있는데, 알림은 Celery 워커(주문 처리) 같은 다른 프로세스에서 생기므로 연결 0개에 broadcast되고
사라졌다. 앱 쪽 `LiveWsClient`도 `/ws/live`에 필수인 `?token=`을 붙이지 않아 서버가 항상 연결을 닫았다(close code 1008).

## 결정

- 모든 프로세스의 `get_notification_service()`는 `RedisPubSubChannel` 하나를 쓴다. `channel:notifications`에
  `{"type", "message"}` JSON을 발행하고, 발행 실패는 로그만 남긴다 (알림 때문에 주문 처리가 멈추면 안 된다).
- API 프로세스는 FastAPI lifespan에서 `run_notification_relay`를 띄워 구독 → `ws_manager.broadcast`. Redis 연결이 끊기면
  2초 뒤 다시 구독한다.
- `OrderExecutionFacade`에 선택적 `notifier`를 주입해 `order_filled`, `order_rejected`, `order_cancelled`, `order_unknown`을 알린다.
- 앱: `LiveWsClient`가 저장된 토큰을 쿼리 파라미터로 붙이고, 토큰이 없으면 연결하지 않으며, 4401(토큰 거부)이면 재연결 대신
  로그아웃한다. `liveNotificationsProvider`로 받은 알림을 하단 알림줄로 보여 준다.

## 검토한 대안

| 대안 | 장점 | 단점 | 고르지 않은 이유 |
|---|---|---|---|
| Redis Streams | 구독자가 없을 때도 보관, 재전송 가능 | 소비 위치 관리·정리 작업 필요 | 알림은 "빨리 알려 주기" 용도이고 기준 기록은 DB에 있음 |
| 워커가 API의 내부 HTTP 엔드포인트 호출 | 추가 인프라 없음 | API 주소·인증을 워커가 알아야 하고, API가 내려가 있으면 워커가 타임아웃을 기다림 | 이미 쓰는 Redis가 더 단순 |
| 앱이 주문 목록을 주기적으로 폴링 | 서버 변경 없음 | 지연, 불필요한 요청 | 실시간 알림이 목표 |
| Redis Pub/Sub + API 릴레이 (채택) | 이미 있는 Redis 사용, 프로세스 수와 무관 | 구독자가 없을 때 발행된 알림은 유실 | 아래 결과 참고 |

## 결과

- 워커에서 발행한 알림이 `/ws/live`에 붙은 앱까지 도착한다 (실제 Redis + FastAPI 앱 테스트로 확인).
- API 재시작 중에 생긴 알림은 유실된다. 앱의 주문 내역 화면(DB 기준)으로 확인할 수 있다.
- 시세 틱은 이 경로로 보내지 않는다 (앱의 `priceTickStreamProvider`는 아직 받을 메시지가 없다).
- 여러 API 인스턴스를 띄우면 각 인스턴스가 구독해 자기 연결에 보낸다 (현재 구성은 API 1개).
