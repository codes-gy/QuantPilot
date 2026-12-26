# QuantPilot 아키텍처

시장을 실시간 감시하고 설정한 전략에 따라 자동으로 매매를 실행하는 개인용 자산 관리 앱.

## 1. 전제 조건

- 단일 사용자 프로젝트 (다중 테넌트 SaaS 아님) — 인증은 앱 접근 제어 수준으로 단순화
- 1차 연동 브로커: 한국투자증권 KIS Developers (국내 주식, REST + WebSocket)
- 2차 연동 브로커: Upbit (코인, REST + 공개 WebSocket) — 어댑터는 구현됨(실계좌 미검증). Upbit은 모의투자 서버가 없어 paper 모드는 시뮬레이션 체결을 쓴다. 이를 위해 브로커 계층을 자산군 공용 인터페이스로 설계
- Task Queue: Celery + Redis
- 배포: 로컬 Docker Compose (클라우드 배포는 이후 단계)

## 2. 시스템 구성도

```mermaid
flowchart LR
    subgraph Broker["증권사 / 거래소"]
        KIS[KIS WebSocket/REST]
        UPBIT[Upbit WebSocket/REST]
    end

    subgraph Backend["Backend (FastAPI)"]
        ING[ingestor\nasyncio 상시 프로세스]
        REDIS[(Redis\n시세 캐시 + pub/sub + kill switch)]
        RUN[strategy-runner\nasyncio 상시 프로세스]
        GUARD[RiskGuard]
        CW[celery-worker\n주문 실행, 체결 확인 task]
        CB[celery-beat\n정기 작업 예약]
        API[FastAPI\nREST + /ws/live]
        PG[(PostgreSQL\n주문/계좌/시세 이력)]
    end

    APP[Flutter App]

    KIS -- tick --> ING
    UPBIT -- tick --> ING
    ING -- cache/publish --> REDIS
    REDIS -- subscribe --> RUN
    RUN -- 비상 정지 확인 --> GUARD
    RUN -- 신호 발생 시 주문 task --> CW
    CW -- 주문 직전 한도 확인 --> GUARD
    CW -- place_order --> KIS
    CW -- place_order --> UPBIT
    CW -- 상태 기록 --> PG
    CB -- 토큰 갱신, 체결 확인, 잔고 대조 task --> CW
    API -- 조회/CRUD --> PG
    API -- 최신 시세 조회 --> REDIS
    API -- 실시간 릴레이 --> APP
    APP -- REST 호출 --> API
    APP -- 비상정지 --> GUARD
```

## 3. 프로세스 분리 이유

| 프로세스 | 특성 | Celery로 하지 않는 이유 |
|---|---|---|
| `ingestor` | 장시간 유지되는 WebSocket 연결 | Celery task는 짧은 실행 단위에 최적화, 상시 연결에는 부적합 |
| `strategy-runner` | Redis pub/sub을 구독하는 반응형 루프 | 동일하게 상시 실행이 필요, 폴링 대신 이벤트 기반으로 지연 최소화 |
| `celery-worker` | 주문 제출, 체결 확인, 잔고 대조, 토큰 갱신. 브로커 응답을 기다리는 짧은 작업 | Celery를 쓴다. 러너가 브로커 응답을 기다리지 않게 큐로 나눈다. 주문 task는 자동 재시도하지 않고 30초가 지나면 버린다. 앱이 주문을 취소하는 기능은 아직 없다 (어댑터의 `cancel_order`는 부르는 곳이 없음) |
| `celery-backtest-worker` | 백테스트 실행 (`backtest` 큐, 동시 실행 1개) | Celery를 쓰되 `celery-worker`와 큐를 나눈다. 같은 워커에서 돌면 백테스트가 끝날 때까지 주문과 체결 확인이 밀린다 |
| `celery-beat` | 정기 작업을 큐에 넣는 스케줄러. KIS 토큰 갱신(6시간), 체결 확인(10초), 증권사 잔고 대조(5분) | Celery를 쓴다. 실제 작업은 `celery-worker`가 한다 |

`docker-compose.yml`에 여섯 개 서비스(api, ingestor, strategy-runner, celery-worker, celery-backtest-worker, celery-beat) + postgres + redis로 정의되어 있다.

## 4. 데이터 흐름

1. **시세 수집**: `ingestor`가 KIS/Upbit WebSocket을 구독해 틱을 수신 → `market_data/redis_cache.py`(`PriceCachePort` 구현)를 통해 Redis에 `price:{asset_class}:{symbol}` 키로 캐싱하고 동일 채널에 publish
2. **전략 평가**: `strategy-runner`가 Redis pub/sub을 구독 → 틱이 들어올 때마다 해당 심볼을 감시하는 활성 전략만 `strategy/engine.py`로 평가 (이동평균 교차, 가격 임계값 등 규칙 기반). 포지션이 종목당 하나라 한 종목에는 활성 전략을 하나만 둔다 — 켜기 API가 409로 막고, 그래도 둘 이상이면 러너가 그 종목을 평가하지 않는다 ([ADR 0011](./docs/adr/0011-one-active-strategy-per-symbol.md))
3. **리스크 체크**: 러너는 매 틱 손절 조건을 평가해 매도 신호를 낸다 (손절 → 청산 규칙 → 진입 규칙 순서, 쿨다운·미체결 주문 확인 후 제출). 한도는 러너가 아니라 워커가 주문 직전에 확인한다. `OrderExecutionFacade`가 종목 단위 잠금(Postgres advisory lock) 안에서 kill switch, 포지션 한도(보유 수량 + 미체결 매수 + 이번 수량, 실행 시점의 활성 전략 설정 기준), 매도 수량(보유 수량 - 미체결 매도 이내)을 확인하고 주문을 `pending`으로 기록한다 ([ADR 0019](./docs/adr/0019-check-and-record-orders-under-symbol-lock.md))
4. **주문 실행**: 러너의 신호는 `trading/tasks.py`의 Celery task로 큐에 들어가고(30초가 지나면 버림), 워커가 3의 확인과 기록을 마친 뒤 브로커에 보낸다. `broker/factory.py`가 `TRADING_MODE`(paper/live)와 자산군에 따라 어댑터를 선택(KIS 모의/실전, Upbit 실전, paper 코인은 시뮬레이션 체결) → 결과를 `orders` 테이블에 기록. KIS처럼 접수와 체결이 분리된 브로커는 celery-beat가 10초마다 체결을 확인한다 (단일 실행 락 + 주문 행 조건부 갱신, [ADR 0012](./docs/adr/0012-single-flight-fill-poll-with-conditional-update.md))
5. **클라이언트 갱신**: 알림(주문 체결/거부/확인 필요 등)은 어느 프로세스에서 생기든 Redis Pub/Sub `channel:notifications`로 발행되고, API 프로세스의 릴레이가 구독해 `/ws/live?token=<JWT>`에 연결된 Flutter 앱으로 보낸다 ([ADR 0014](./docs/adr/0014-relay-notifications-through-redis-pubsub.md)). 시세 틱은 API 프로세스가 `channel:price:*`를 패턴 구독해 종목별 최신 틱만 `PRICE_RELAY_INTERVAL_SECONDS`(기본 0.5초)마다 `type: price`로 보낸다 ([ADR 0016](./docs/adr/0016-relay-price-ticks-with-per-symbol-throttle.md))
6. **이력 저장**: 체결 이력은 PostgreSQL에 저장한다. 시세 캔들은 백테스트가 요청한 구간만 받아 `candles`에 저장한다 (대용량화 시 TimescaleDB 확장 도입 권장)
7. **백테스트**: `POST /backtests`가 요청을 `backtest_runs`에 적고 `backtest` 큐에 넣으면, 전용 워커가 업비트 공개 캔들(없는 구간만)을 받아 `backtest/engine.py`를 돌린다. 판단은 러너와 같은 `strategy/decision.py`, 체결 반영은 실거래와 같은 `OrderExecutionFacade`가 하되 가상 브로커와 메모리 저장소를 쓴다. 신호가 난 봉의 다음 봉 시가에 체결하고, 앱은 `GET /backtests/{id}`를 주기적으로 조회한다 ([ADR 0018](./docs/adr/0018-backtest-with-live-decision-code.md))

## 5. 안전장치 설계

- **Live 모드 기동 검사**: `TRADING_MODE=live`인데 `SECRET_KEY`가 기본값이거나 `KIS_LIVE_*`가 비어 있으면 `Settings.assert_safe_to_start()`가 기동을 거부한다. api(`app/main.py`)뿐 아니라 celery-worker·celery-beat(`app/celery_app.py`), strategy-runner, ingestor도 시작할 때 같은 검사를 거친다.

- **모의/실전 분리**: `TRADING_MODE` 환경변수(paper/live)가 유일한 스위치이며 브로커 선택은 `broker/factory.py` 한 곳에서만 분기한다. 데이터도 모드별로 나뉜다: `positions`는 `(trading_mode, symbol)` 단위로 유일하고, `SqlAlchemyOrderRepository`/`SqlAlchemyPositionRepository`는 생성 시 모드를 필수로 받아 그 모드의 행만 읽고 쓴다 (미체결 주문 확인, 체결 폴링 대상, 대시보드 조회 포함). 일일 실현손익 Redis 키도 `daily_pnl:{mode}:{KST 날짜}`로 나뉜다. KIS는 모의투자 전용 서버·자격증명이 별도로 존재하고, Upbit은 모의투자 서버가 없어 `paper` 모드에서는 팩토리가 `broker/upbit/paper.py`의 시뮬레이션 어댑터를 돌려준다. 이 어댑터는 Upbit 주문 API를 호출하지 않고 시세 캐시의 최신가(+수수료 0.05% 가정)로 즉시 체결 결과를 만들며, 최신가가 없으면 주문을 거부한다. 실제 Upbit 어댑터도 `live=False`이면 주문 API 호출 전에 `NotImplementedError`로 막는다 (`broker/upbit/client.py`의 `_require_live`, 이중 방어).
- **비상 정지(kill switch)**: Redis의 `kill_switch:global` 키 하나로 전체 신규 주문을 즉시 차단. 앱 대시보드에 상시 노출되는 버튼 → `POST /risk/kill-switch/engage` → 이후 모든 주문 경로(`RiskGuard.assert_can_trade`)가 이 값을 먼저 확인한다.
- **손절/포지션 한도**: 손절(`stop_loss_pct`)은 러너가 매 틱 `strategy/decision.py`에서 `risk/guard.py`의 `stop_loss_violation`으로 평가해 매도 신호를 만든다. 포지션 한도(`max_position_size`)는 주문 직전 `OrderExecutionFacade`가 `RiskGuard.check_position_size`로 다시 확인한다 — 전략이 없거나 활성 상태가 아니어서 한도를 모르면 매수를 거부하고, 보유 수량에서 미체결 매도를 뺀 것보다 많은 매도도 거부한다. 확인과 주문 기록은 종목 단위 잠금 안에서 함께 해서, 큐에 밀린 주문이 동시에 실행돼도 한도를 넘지 않는다. 거부되면 `RiskLimitExceededError`가 나고 브로커는 호출되지 않는다.
- **일일 손실 한도**: 전략별 손절과는 별개로, 계좌 전체 기준 상위 서킷브레이커. 매도 체결마다 실현손익을 `DailyPnlRepository`(Redis, KST 날짜 기준 자동 리셋)에 누적하고, `DAILY_LOSS_LIMIT_KRW`를 넘으면 `RiskGuard`가 kill switch를 자동 발동한다 — 그 뒤로는 기존 kill switch 경로가 모든 신규 주문을 그대로 차단한다.
- **Kill switch 감사 로그**: kill switch on/off 상태 자체는 Redis(`KillSwitchRepository`)에 있지만, "언제 왜 발동됐는지"는 별도로 Postgres(`KillSwitchAuditLogRepository`)에 영구 기록한다 — 알림을 놓쳐도 나중에 이력을 되짚어볼 수 있다.
- **멱등성과 결과 불명 주문**: 모든 주문은 `client_order_id`를 미리 발급하고(`Order.client_order_id` unique 제약), 같은 키로 다시 들어온 주문은 상태와 무관하게 브로커로 다시 보내지 않는다. KIS order-cash에는 이 키를 실어 보낼 필드가 없어 브로커 쪽 멱등성은 없다 — 그래서 주문 task는 자동 재시도하지 않는다. Upbit은 이 키를 `identifier`로 보내므로, 응답이 불확실하면(타임아웃, 5xx 등) 그 키로 주문을 조회해 접수됐는지 먼저 확인한다. 그래도 접수 여부를 모르는 주문은 `unknown` 상태로 남고, 브로커 주문번호 없는 `pending`과 함께 사람이 정리할 때까지 같은 종목 신규 주문을 막는다 (`docs/runbook.md` 4절).
- **KIS 주문 종료 처리**: 체결 조회는 주문 기록 날짜(KST)로 하고, 거부(`rjct_qty`)는 `rejected`, 취소 확인과 지난 거래일의 미체결 잔량은 `cancelled`로 닫아 종목 차단을 푼다. 지난 날짜로 조회해도 주문이 없으면 추측하지 않고 `unknown`으로 남긴다 ([ADR 0013](./docs/adr/0013-close-kis-orders-by-order-date.md)).
- **줄어든 체결 수량**: 누적 체결 수량이 이미 반영한 값보다 적게 조회되면 저장하지 않는다. 진행 중이라는 응답이면 다음 폴링이 다시 확인하고, 끝났다는 응답이면 기존 수량과 단가를 지킨 채 `unknown`으로 남긴다.
- **체결 반영의 원자성**: 체결이 확인되면 주문 행 갱신과 포지션 갱신을 한 DB 트랜잭션(`TradingUnitOfWork`)으로 커밋한다. 중간에 실패하면 둘 다 사라져 다음 폴링이 같은 체결을 다시 반영한다. Redis 일일 손익 누적과 체결 알림은 커밋 뒤에만 한다 ([ADR 0015](./docs/adr/0015-settle-fills-in-one-transaction.md)).
- **증권사 잔고 대조**: 5분마다 증권사 잔고와 `positions`의 수량을 비교한다. 미체결 주문이 있는 종목은 건너뛰고, 같은 차이가 연속 두 번 보이면 `position_mismatches`에 기록하고 알린 뒤 그 종목의 신규 매수만 거부한다. 매도와 손절은 막지 않고 포지션을 자동으로 고치지 않는다. 수량이 다시 맞으면 풀린다. 국내 주식은 평일 08시부터 18시까지만 비교하고, paper 코인은 비교할 잔고가 없어 뺀다 ([ADR 0020](./docs/adr/0020-block-buys-when-broker-balance-differs.md)).
- **관측성**: `LOG_FORMAT=json`이면 모든 프로세스가 한 줄 JSON 로그를 남기고, 주문 제출·체결 반영은 `event`·`client_order_id` 필드로 찾을 수 있다. 주문 지표(`orders_total`, `order_fills_total`, `order_broker_seconds_*`)는 Redis 해시에 쌓이고 `GET /api/v1/metrics`(로그인 필요)가 Prometheus 텍스트로 보여준다 ([ADR 0017](./docs/adr/0017-structured-logs-and-order-metrics-in-redis.md)).
- **자격증명 분리**: `.env`에서 paper/live 앱키·시크릿을 완전히 분리된 변수로 관리하고, 어느 쪽을 쓸지는 `broker/factory.py`의 `kis_credentials()` 한 곳에서만 고른다. KIS 어댑터는 자격증명을 생성자로만 받고, 토큰 갱신 task는 현재 모드의 토큰만 갱신한다.

## 6. 헥사고날 아키텍처 (포트 & 어댑터)

`broker/`(base.py=포트, kis/·upbit/=어댑터)의 패턴을 모든 feature에 동일하게 적용한다.

- **`ports.py`**: 해당 feature의 서비스/도메인 로직이 의존하는 추상 인터페이스(ABC). 저장소가
  DB인지 Redis인지, 알림 채널이 무엇인지 등은 여기서 드러나지 않는다.
- **어댑터** (`repository.py`, `redis_repository.py`, `redis_cache.py`, `redis_channel.py` 등):
  포트를 구체 인프라(SQLAlchemy, Redis, WebSocket)로 구현한다. 인프라를 교체하거나
  테스트용 in-memory 구현체로 바꿔도 이 파일들만 손대면 된다.
- **`service.py`**: 애플리케이션 서비스. 생성자로 포트를 주입받아 오케스트레이션만 담당하고,
  구체 어댑터를 직접 import하지 않는다.
- **조립 지점**: `router.py`(또는 `factory.py`)가 유일하게 구체 어댑터를 선택해 서비스에
  주입한다 — `get_<feature>_service()` 형태의 FastAPI dependency 함수가 그 역할을 한다.

적용 범위: `account`, `risk`, `notification`, `strategy`, `trading`, `market_data`, `backtest`.
`strategy/engine.py`처럼 순수 함수로만 이루어진 도메인 로직은 애초에 인프라 의존성이
없어 포트가 필요 없다.

## 7. 폴더 구조 요약

```
QuantPilot/
├── ARCHITECTURE.md
├── docker-compose.yml
├── .env.example
├── backend/                        # FastAPI, Package by Feature + 헥사고날(포트/어댑터)
│   ├── app/
│   │   ├── core/                   # config, security(JWT), deps(인증 dependency), logging, exceptions
│   │   ├── db/                     # SQLAlchemy base/session, Redis client
│   │   ├── ws/                     # Flutter 앱으로의 실시간 릴레이(WS)
│   │   └── features/
│   │       ├── account/            # ports.py, repository.py(어댑터), service.py, router.py(조립)
│   │       ├── broker/             # 자산군 공용 어댑터 인터페이스(포트) + kis/, upbit/(어댑터) — 기준 패턴
│   │       ├── market_data/        # ports.py, redis_cache.py(어댑터), factory.py(조립), ingestor(상시 프로세스)
│   │       ├── strategy/           # ports.py, repository.py, service.py, engine.py(순수 도메인), runner(상시 프로세스)
│   │       ├── trading/            # ports.py(Order/Position), repository.py, service.py, Celery task
│   │       ├── backtest/           # ports.py, engine.py(시뮬레이션), broker.py(가상 브로커), repository.py, service.py, tasks.py
│   │       ├── risk/               # ports.py(KillSwitchRepository), redis_repository.py, guard.py
│   │       └── notification/       # ports.py(NotificationChannel), redis_channel.py(발행 + API 릴레이), factory.py
│   ├── scripts/                    # 일회성 운영 스크립트 (create_user.py 등)
│   ├── alembic/                    # DB 마이그레이션
│   └── tests/
└── frontend/                       # Flutter
    └── lib/
        ├── core/                   # network(Dio/WS 클라이언트), theme, di(Riverpod), constants
        └── features/               # dashboard, market_watch, strategy, orders, account, settings
            └── {feature}/{data,domain,presentation}/
```

## 8. 다음 단계 후보

- Upbit·KIS 체결 조회를 실제 계좌로 검증 (둘 다 공식 문서 기준 구현, 실계좌 미검증)
- 전략 엔진 규칙 타입 확장 (RSI, 볼린저밴드 등)
- 국내 주식 백테스트 (KIS 기간별 시세 어댑터, 실계좌 앱키로 확인 필요)
- 알림 채널 확장 (푸시 알림, 이메일)
- 시계열 데이터 규모가 커지면 TimescaleDB 도입 검토
- 클라우드 인프라 구성 및 배포 자동화(CD)
