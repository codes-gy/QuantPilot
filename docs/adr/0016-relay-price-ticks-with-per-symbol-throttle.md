# 0016. 시세 틱은 API 프로세스가 패턴 구독으로 받아 종목당 일정 간격마다 최신 틱만 앱에 보낸다

- 상태: 제안됨 (PR 리뷰 대기)
- 날짜: 2026-12-05

## 맥락

ingestor는 틱마다 Redis `channel:price:{asset_class}:{symbol}`로 발행하지만 구독자는 strategy-runner뿐이었다.
앱에는 `type: price`를 기다리는 `priceTickStreamProvider`와 `MarketWatchScreen`이 있었지만 메시지가 오지 않았고, 화면도
어디서도 열리지 않았다. 틱은 종목당 초당 여러 건 들어올 수 있어서 그대로 보내면 모바일 앱에 불필요한 트래픽이 된다.

## 결정

- API lifespan에서 `run_price_relay`가 `PSUBSCRIBE channel:price:*`로 모든 틱을 받는다 (채널 이름 형식은 `redis_cache.py` 한 곳에 둠).
- `LatestTickCoalescer`가 (자산군, 종목)별 **최신 틱 하나**만 들고 있고, `PRICE_RELAY_INTERVAL_SECONDS`(기본 0.5초)마다 모아 둔
  틱을 `{"type":"price","asset_class","symbol","price","volume","timestamp"}`로 broadcast한다. 종목당 interval마다 최대 1건.
- 형식이 잘못된 틱은 버리고 개수만 센다. broadcast 실패는 기록만 하고 루프는 계속 돈다. Redis가 끊기면 2초 뒤 다시 구독한다.
- 앱: 전략 메뉴의 "실시간 시세"로 `MarketWatchScreen`을 열고, 가격은 천 단위로 표시한다.

## 검토한 대안

| 대안 | 장점 | 단점 | 고르지 않은 이유 |
|---|---|---|---|
| 틱마다 그대로 전달 | 가장 단순, 지연 최소 | 종목당 초당 수십 건이 앱으로 감 | 화면에 필요한 건 최신가 하나 |
| 첫 틱 보내고 interval 동안 버리기(leading throttle) | 첫 틱 지연 없음 | interval 안 마지막 가격이 안 보일 수 있음 | 화면이 오래된 가격에 멈출 수 있음 |
| 클라이언트별 구독 종목 관리 | 필요한 종목만 전송 | 구독 프로토콜·상태 관리 필요 | 1인용 앱이고 감시 종목은 켜진 전략 수만큼이라 적음 |
| ingestor가 직접 앱 WebSocket으로 전송 | 홉 하나 줄어듦 | WebSocket 연결은 API 프로세스에만 있음 | 알림 릴레이(ADR 0014)와 같은 구조로 통일 |

## 결과

- 단위 테스트: 한 interval 안에 3종목 × 100틱 → broadcast 3건(각 종목 마지막 가격).
- 실제 Redis + FastAPI 앱 `/ws/live` 테스트: 한 종목 틱 50개를 연달아 발행 → 앱이 받은 시세 메시지 1~2건, 마지막 가격 70,049.
- 최대 지연은 interval(0.5초)만큼 늘어난다. Pub/Sub이라 API 재시작 중 틱은 유실된다(다음 틱이 곧 옴).
- 시세는 ingestor가 감시하는 종목(켜진 전략의 종목)만 들어온다.
