# 워커에서 생긴 알림이 앱에 닿지 않았고, 앱은 실시간 채널에 연결조차 못 했다

## 문제 (왜 중요했나)

자동매매에서 주문 체결·거부·확인 필요 같은 이벤트는 사람이 빨리 알아야 한다. 백엔드에 알림 서비스와 `/ws/live` 채널이 있었지만
두 군데가 끊겨 있어 실제로는 아무 알림도 앱에 닿지 않았다.

## 분석

- 원인 (수정 전 `b719800`)
  - `backend/app/features/notification/factory.py:12`, `ws_channel.py:17`: 알림 채널은 같은 프로세스의 `ws_manager.broadcast`.
    앱 연결은 API 프로세스에만 있고, 알림을 만드는 쪽은 Celery 워커 등 다른 프로세스라 연결 0개에 보냄
  - `frontend/lib/core/network/ws_client.dart:25`: `/ws/live`에 필수인 `?token=` 없이 연결 → 서버가 닫고, 앱은 최대 30초 간격으로
    재연결을 계속 반복
  - 주문 경로(`OrderExecutionFacade`)는 알림을 보내지 않음
- 재현: FastAPI `TestClient`로 `/ws/live`(토큰 없음), `/ws/live?token=bad`에 연결해 close code 확인
- 대안 비교: [ADR 0014](../adr/0014-relay-notifications-through-redis-pubsub.md)
- 선택: 모든 프로세스는 Redis Pub/Sub으로 발행, API가 구독해 WebSocket으로 릴레이. 앱은 토큰을 붙여 연결.

## 조치

- 커밋 `848b4fb`(백엔드), `979c139`(앱) (브랜치 `improve/phase2`, PR #13)
- 백엔드: `notification/redis_channel.py`(새 파일), `notification/factory.py`, `main.py`(lifespan 릴레이), `trading/facade.py`·`tasks.py`(주문 알림),
  `ws_channel.py` 삭제
- 앱: `core/network/ws_client.dart`, `core/di/providers.dart`, `main.dart`(알림줄), `test/ws_client_test.dart`, `test/widget_test.dart`
- 테스트: `tests/features/test_notification_relay.py` 6개(2개는 실제 Redis), 파사드 알림 2개, Flutter `ws_client_test.dart` 5개

## 결과

| 지표 | 수정 전 | 수정 후 |
|---|---|---|
| 토큰 없이 `/ws/live` 연결 (앱의 수정 전 동작) | 서버가 close code 1008로 닫음 | 앱이 `?token=<JWT>`를 붙여 연결 |
| 잘못된 토큰 | close code 4401 → 앱은 재연결 반복 | 4401 → 앱은 재연결 대신 로그아웃 |
| 다른 프로세스가 발행한 알림이 `/ws/live` 클라이언트에 도착 | 경로 없음 (같은 프로세스 broadcast만) | 도착 (`order_filled` 1건 수신 확인) |
| 주문 체결/거부/확인 필요 알림 | 없음 | `order_filled`, `order_rejected`, `order_cancelled`, `order_unknown` |
| Flutter `flutter test` | 21 passed | 26 passed |
| Flutter `flutter analyze` | No issues | No issues |

측정 방법: close code는 FastAPI `TestClient` 실행 출력. 릴레이는 로컬 Docker Redis 7(alpine) + 실제 FastAPI 앱(lifespan 포함)에
WebSocket으로 붙은 상태에서 별도 Redis 클라이언트로 발행해 수신을 확인. Flutter는 Docker `ghcr.io/cirruslabs/flutter:3.44.0`
(Dart 3.12)에서 실행했는데, `pubspec.yaml`이 Dart `^3.13.0`을 요구해 **임시 복사본에서만** SDK 제약을 `^3.12.0`으로 낮춰 돌렸다
(저장소의 pubspec은 바꾸지 않음, 수정 전·후 같은 조건). 실제 기기·브라우저에서 앱을 띄워 본 확인은 하지 않았다.
