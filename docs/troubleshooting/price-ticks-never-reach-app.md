# 시세 틱이 앱까지 오지 않았고, 시세 화면은 열 수도 없었음

## 문제(왜 중요했나)

앱에는 `type: price` 메시지를 기다리는 `priceTickStreamProvider`와 `MarketWatchScreen`이 있었지만, 백엔드는 시세를
`/ws/live`로 보내지 않았어요. 화면도 어디에서도 열리지 않았어요. 전략이 보고 있는 가격을 사용자가 확인할 방법이 없었어요.

## 분석

- 원인: ingestor는 `channel:price:{asset_class}:{symbol}`로 발행(`market_data/redis_cache.py`)하지만 구독자는 strategy-runner뿐이었고,
  API 프로세스에는 알림 릴레이(`channel:notifications`)만 있었어요. `MarketWatchScreen`을 생성하는 코드가 `frontend/lib`에 없었어요.
- 고려한 점: 틱은 종목당 초당 여러 건 들어올 수 있어 그대로 보내면 트래픽이 커요. 화면에는 최신가만 필요해요.
- 대안 비교: [ADR 0016](../adr/0016-relay-price-ticks-with-per-symbol-throttle.md)

## 조치

- 백엔드: API lifespan에 `run_price_relay`(패턴 구독 + 종목별 최신 틱만 0.5초마다 전송), `PRICE_RELAY_INTERVAL_SECONDS` 설정.
- 앱: 전략 메뉴에 "실시간 시세" → `MarketWatchScreen`. 천 단위 표시, 시세 전에는 "시세 대기 중".
- 메뉴 항목이 늘어 800×600에서 15px 넘치는 것을 테스트로 확인하고 스크롤되게 고쳤어요.
- 4차 PR `feat(market-data)`, `feat(frontend)` 커밋

## 결과

| 지표 | 수정 전 | 수정 후 |
|---|---|---|
| 한 종목 틱 50개 연속 발행 시 앱이 받은 시세 메시지 (실제 Redis + FastAPI) | 0건 | 1~2건 (마지막 가격 70,049) |
| 한 interval에 3종목 × 100틱 → broadcast | (릴레이 없음) | 3건 |
| Flutter 테스트 | 26 passed | 28 passed |

측정 방법: `backend/tests/features/test_price_relay.py`(Docker `redis:7-alpine`), `frontend/test/market_watch_live_test.dart`
(Docker `ghcr.io/cirruslabs/flutter:3.44.0`). 실제 기기·브라우저 실행과 실제 시세 수신(KIS/Upbit 연결)은 하지 않았어요.
