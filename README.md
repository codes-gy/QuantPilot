# QuantPilot

> 실시간 시세로 전략을 평가해 KIS(국내 주식)·Upbit(코인) 주문까지 자동으로 내는 1인용 자동매매 백엔드 + Flutter 앱.
> 주문 직전 리스크 재확인, 모의/실전 데이터 분리, 결과 불명 주문 재전송 금지, 체결 중복 반영 방지, 체결 반영 원자성을
> 백엔드 테스트 369개(Postgres·Redis 포함)와 장애 시나리오 테스트로 확인합니다.

<!-- TODO: 시연 GIF/스크린샷 경로가 생기면 여기에 추가 (현재 저장소에 없음) -->

시장을 실시간 감시하고, 설정한 전략에 맞춰 자동으로 주식과 코인을 매매해 주는
**개인용** 스마트 자산 관리 앱입니다. 다중 테넌트 SaaS가 아니라 1인 사용자 기준으로
설계되어 있습니다.

- 아키텍처와 데이터 흐름, 안전장치 설계: [`ARCHITECTURE.md`](./ARCHITECTURE.md)
- 실전(live) 모드 전환 전 체크리스트: [`docs/runbook.md`](./docs/runbook.md)
- 백엔드(FastAPI): [`backend/`](./backend)
- 프론트엔드(Flutter): [`frontend/`](./frontend) — 화면별 구현 상태와 계획은 [`frontend/PLANNING.md`](./frontend/PLANNING.md) 참고
- 서버 배포: [`deploy/README.md`](./deploy/README.md)

## 맡은 부분

개인 프로젝트입니다. 설계, 백엔드(FastAPI·Celery·상시 프로세스), Flutter 앱, Docker Compose/배포
스크립트를 한 사람이 맡았습니다.

## 핵심 문제와 해결

| 문제 | 해결 | 결과 |
|---|---|---|
| live 모드 기동 검사가 API 프로세스에서만 돌고, 실제 주문을 내는 워커·러너는 검사 없이 기동 | 주문 경로 프로세스 진입점마다 같은 검사 ([ADR 0006](./docs/adr/0006-startup-guard-in-every-process.md)) | [기록](./docs/troubleshooting/live-startup-guard-only-in-api.md) |
| 주문 직전에 포지션 한도·보유 수량을 다시 확인하지 않음 (러너 검사는 항상 통과) | 워커가 실행 시점 DB 기준으로 재확인, 한도를 모르면 매수 거부 ([ADR 0007](./docs/adr/0007-refuse-buy-without-known-position-limit.md)) | [기록](./docs/troubleshooting/position-limit-not-rechecked-before-order.md) |
| 포지션·미체결 주문·일일 손익이 paper/live로 나뉘지 않음 | `positions.trading_mode` + 모드 필수 저장소, 기존 데이터는 추측하지 않는 마이그레이션 ([ADR 0008](./docs/adr/0008-separate-trading-data-by-mode.md)) | [기록](./docs/troubleshooting/paper-live-data-mixed.md) |
| KIS 네트워크 오류 시 접수 여부를 모르는 주문이 남고 다시 주문될 수 있음 | 결과 불명 주문은 `unknown`으로 남기고 재전송·자동 재시도 금지 ([ADR 0009](./docs/adr/0009-never-resend-unknown-orders.md)) | [기록](./docs/troubleshooting/kis-unknown-order-state.md) |
| paper 모드 코인 주문이 문서와 달리 시뮬레이션 체결 없이 매번 거부됨 | 시세 캐시 최신가로 체결을 흉내 내는 paper 전용 어댑터 ([ADR 0010](./docs/adr/0010-simulate-paper-crypto-fills-from-price-cache.md)) | `rejected` → `filled`, [기록](./docs/troubleshooting/paper-crypto-orders-always-rejected.md) |
| 체결 확인 폴링이 겹치면 같은 체결이 두 번 반영됨 | Redis 단일 실행 락 + 주문 행 조건부 UPDATE ([ADR 0012](./docs/adr/0012-single-flight-fill-poll-with-conditional-update.md)) | Postgres 동시 실행에서 실현손익 2배 → 1배, [기록](./docs/troubleshooting/overlapping-fill-polls-double-count.md) |
| KIS 거부·취소·당일 만료 주문이 `accepted`로 남아 그 종목 매매가 계속 막힘 | 주문 날짜로 조회, 거부·취소·지난 거래일 잔량을 최종 상태로 ([ADR 0013](./docs/adr/0013-close-kis-orders-by-order-date.md)) | [기록](./docs/troubleshooting/kis-closed-orders-block-symbol.md) |
| 같은 종목을 감시하는 전략들이 포지션 하나를 함께 씀 | 종목당 활성 전략 1개 (켜기 409 + 러너 방어) ([ADR 0011](./docs/adr/0011-one-active-strategy-per-symbol.md)) | [기록](./docs/troubleshooting/strategies-share-one-position.md) |
| 전략 러너의 핵심 판단에 테스트가 없음 | DB·Celery 없이 판단만 검증하는 단위 테스트 12개 | [기록](./docs/troubleshooting/strategy-runner-untested.md) |
| KIS 자격증명을 factory 밖에서 고르고 paper 모드에서도 실전 토큰 발급 | `factory.kis_credentials()` 한 곳에서만 선택, 토큰 갱신은 현재 모드만 | [기록](./docs/troubleshooting/kis-credentials-chosen-outside-factory.md) |
| 워커에서 생긴 알림이 앱에 닿지 않고, 앱은 토큰 없이 `/ws/live`에 연결해 항상 거부됨 | Redis Pub/Sub 발행 + API 릴레이, 앱은 토큰을 붙여 연결 ([ADR 0014](./docs/adr/0014-relay-notifications-through-redis-pubsub.md)) | [기록](./docs/troubleshooting/notifications-never-reach-app.md) |
| 장애 상황(네트워크 오류, 워커 재시작, 폴링 중복)을 묶어 확인하는 테스트가 없음 | 주문 경로 전체를 도는 시나리오 테스트 7개 (작성 중 폴링 루프 버그 1건 수정) | [기록](./docs/troubleshooting/failure-scenarios.md) |
| 부분체결이 나뉜 주문을 누적 평균가로 반영하고, KIS 응답에 우리 주문이 없으면 다른 주문 행을 씀 (4차 리뷰) | 구간 단가 계산, 주문번호가 같은 행만 사용 | 평단가 70,720 → 71,200, [기록](./docs/troubleshooting/partial-fill-settled-at-cumulative-average.md) |
| 폴링 중 한 주문 오류 뒤 rollback이 나머지 주문 확인을 멈춤 (4차 리뷰) | 주문 키만 들고 돌며 주문마다 다시 읽기 | Postgres 테스트 1 failed → passed, [기록](./docs/troubleshooting/poll-loop-stops-after-rollback.md) |
| 큐에 밀린 같은 종목 주문이 함께 실행되면 한도 확인을 나란히 통과하고, 미체결 매도를 빼지 않아 같은 보유분을 두 번 팔 수 있음 | 종목 단위 advisory lock 안에서 확인과 기록, 미체결 매도 차감, 주문 task 30초 만료 ([ADR 0019](./docs/adr/0019-check-and-record-orders-under-symbol-lock.md)) | Postgres 동시 실행에서 3건 전송이 1건으로 |
| 누적 체결 수량이 줄어든 조회 결과를 저장해 다음 조회에서 같은 체결을 다시 반영 | 줄어든 수량은 저장하지 않고, 끝났다는 응답이면 `unknown`으로 남김 (ADR 0019) | 10주 주문의 포지션 14주가 10주로 |
| 체결 반영 도중 워커가 죽으면 체결이 포지션에서 빠지거나 같은 수량을 다시 팔 수 있음 | 주문 행 + 포지션을 한 트랜잭션으로 커밋, 손익·알림은 커밋 뒤 ([ADR 0015](./docs/adr/0015-settle-fills-in-one-transaction.md)) | 종료 흉내 테스트 2 failed → passed, [기록](./docs/troubleshooting/fill-lost-when-worker-dies-mid-settlement.md) |
| 시세 틱이 앱까지 오지 않고 시세 화면은 열 수도 없음 | API 패턴 구독 + 종목당 0.5초마다 최신 틱만 전송, 전략 메뉴에서 화면 열기 ([ADR 0016](./docs/adr/0016-relay-price-ticks-with-per-symbol-throttle.md)) | 틱 50개 → 앱 1~2건, [기록](./docs/troubleshooting/price-ticks-never-reach-app.md) |
| pubspec의 Dart ^3.13 요구가 툴체인(3.12)과 맞지 않고 CI는 stable을 따라가다 깨짐 | 확인한 하한 ^3.12.0, CI Flutter 3.44.0 고정 | [기록](./docs/troubleshooting/flutter-sdk-constraint-vs-toolchain.md) |
| 주문 흐름을 찾기 어렵고 주문 처리 지표가 없음 | JSON 구조화 로그(`LOG_FORMAT=json`), Redis 공유 주문 지표 + `GET /api/v1/metrics` ([ADR 0017](./docs/adr/0017-structured-logs-and-order-metrics-in-redis.md)) | - |

## 특징

- **모의/실전 분리**: `TRADING_MODE`(paper/live) 하나로만 전환, 자격증명도 분리 보관. 포지션·주문
  조회·일일 손익도 현재 모드의 데이터만 읽고 씁니다 (같은 DB를 써도 모의 포지션으로 실전 주문이 나가지 않음)
- **Live 모드 기동 안전장치**: 실전 모드인데 기본 시크릿 키나 빈 KIS 자격증명이면 api, celery-worker,
  celery-beat, strategy-runner, ingestor 모두 기동 자체를 거부
- **비상 정지(kill switch)**: 버튼 한 번으로 모든 신규 주문 즉시 차단
- **포지션 한도/손절**: 포지션 한도(보유 수량 + 미체결 매수 + 이번 주문)와 매도 한도(보유 수량 - 미체결 매도)는 주문 직전
  워커가 종목 단위 잠금 안에서 DB 기준으로 다시 확인하고, 한도를 모르면 매수를 거부합니다. 손절은 전략 러너가 매 틱 평가해 매도 신호를 냅니다
- **결과 불명 주문 보호**: 브로커 응답을 못 받은 주문은 다시 보내지 않고 `unknown`으로 남겨, 사람이
  확인할 때까지 같은 종목 신규 주문을 막습니다
- **증권사 잔고 대조**: 5분마다 증권사 잔고와 포지션 수량을 비교해, 같은 차이가 두 번 이어지면 알리고 그 종목의 신규 매수만
  막습니다. 매도와 손절은 막지 않고 수량이 다시 맞으면 풀립니다 ([ADR 0020](./docs/adr/0020-block-buys-when-broker-balance-differs.md))
- **체결 중복 반영 방지**: 체결 확인 폴링은 Redis 락으로 한 번에 하나만 돌고, 겹치더라도 주문 행을 먼저 갱신한 쪽만
  포지션·손익에 반영합니다
- **paper 코인 시뮬레이션**: Upbit에는 모의투자 서버가 없어 paper 모드 코인 주문은 시세 캐시 최신가로 체결을 흉내 냅니다
  (Upbit 주문 API 호출 없음)
- **실시간 알림·시세**: 주문 체결/거부/확인 필요 알림과 시세 틱(종목당 0.5초마다 최신가)이 Redis Pub/Sub → API → `/ws/live`로 앱까지 전달됩니다
- **관측성**: `LOG_FORMAT=json` 구조화 로그, 주문 지표 `GET /api/v1/metrics`(Prometheus 텍스트, 로그인 필요)
- **백테스트**: 전략을 켜기 전에 과거 시세(업비트 공개 캔들)로 돌려 봅니다. 실시간 러너와 같은 판단 코드, 실거래와 같은
  체결 반영 코드를 쓰고, 신호가 난 봉의 다음 봉 시가에 체결합니다 ([ADR 0018](./docs/adr/0018-backtest-with-live-decision-code.md))
- **헥사고날 아키텍처(포트 & 어댑터)**: 도메인 로직이 DB·Redis·브로커 API 등 인프라를
  직접 알지 않도록 각 기능이 `ports.py`(인터페이스) + 어댑터 + 서비스 구조로 분리됨
- **자산군 확장 가능 구조**: 브로커 어댑터가 공용 인터페이스로 설계돼 있어 KIS(국내주식)와
  Upbit(코인)을 같은 주문 경로로 다룸

## 기술 스택과 고른 이유

| 영역 | 구성 | 고른 이유 |
|---|---|---|
| 백엔드 | FastAPI, SQLAlchemy(async) + Alembic, PostgreSQL, JWT(pyjwt) + passlib | 브로커 REST/WS 호출이 대부분 I/O 대기라 async 스택으로 통일. 스키마 변경은 Alembic으로 추적 |
| 작업 큐 | Celery + Redis | 주문 실행처럼 짧고 부수효과가 있는 작업을 큐잉하기 위해 (ARCHITECTURE.md 3절) |
| 상시 프로세스 | asyncio 프로세스 (ingestor, strategy-runner) | WebSocket 상시 연결과 pub/sub 반응형 루프는 Celery task 단위에 맞지 않음 (ARCHITECTURE.md 3절) |
| 상태 저장 | Redis (시세 캐시, pub/sub, 일일 손익) | 틱 단위로 읽고 쓰는 값을 DB 왕복 없이 처리 |
| 프론트엔드 | Flutter, Riverpod(상태관리/DI), Dio(REST), WebSocket, fl_chart | 한 코드로 Windows/웹/모바일 화면 |
| 인프라 | Docker Compose (api, ingestor, strategy-runner, celery-worker, celery-backtest-worker, celery-beat, postgres, redis) | 개발 PC와 1GB 서버에서 같은 구성으로 실행 |
| 1차 연동 브로커 | 한국투자증권 KIS Developers (국내 주식) | 모의투자 서버·자격증명이 별도로 있어 paper 모드 검증이 가능 |
| 2차 연동 브로커 | Upbit (코인) | 원화 마켓만. 모의투자 서버가 없어 paper 모드는 시뮬레이션 체결 |

## 구조

```
backend/app/
├── core/        # config(TRADING_MODE, 기동 검사), security, logging, exceptions
├── db/          # SQLAlchemy session, Redis client
├── ws/          # Flutter 앱 실시간 릴레이
└── features/    # account, broker(kis/upbit), market_data, strategy, trading, risk, notification, backtest
frontend/lib/    # Flutter (core + features/{dashboard, orders, strategy, ...})
deploy/          # 1GB 서버 배포 스크립트
docs/            # runbook, adr, troubleshooting
```

자세한 구조와 데이터 흐름은 [`ARCHITECTURE.md`](./ARCHITECTURE.md) 2·4·7절을 참고하세요.

## 실행 방법

```bash
cp .env.example .env   # KIS/Upbit 자격증명 등 채워넣기 (아직 없다면 비워둬도 paper 이전 개발은 가능)
docker compose up --build
```

- API: http://localhost:8000 (`/health`로 상태 확인, `/docs`에서 API 문서)
- 최초 실행 시 마이그레이션과 계정 생성이 필요합니다 — [`backend/README.md`](./backend/README.md) 참고
- 이미 쓰던 DB를 업데이트할 때는 마이그레이션 `c3f1a9d2e7b4`(포지션 모드 분리)가 기존 데이터를 보고
  거부할 수 있습니다 — [`docs/runbook.md`](./docs/runbook.md) 1절 참고

```bash
cd frontend
flutter pub get
flutter run --dart-define=API_BASE_URL=http://localhost:8000/api/v1 --dart-define=WS_URL=ws://localhost:8000/ws/live
```

## 테스트 실행 방법

```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pytest -v
```

DB/Redis 없이도 통과합니다 (RiskGuard/OrderExecutionFacade는 포트 인터페이스에만 의존하도록
설계되어 있어, 테스트에서는 인메모리 fake로 대체합니다). 이 경우 Postgres가 필요한 `tests/db`와 실제 Redis가
필요한 테스트는 건너뜁니다 (304 passed, 65 skipped). 장애 시나리오만 돌리려면 `pytest tests/scenarios -v`.

마이그레이션, 저장소의 모드 필터, 동시 폴링, Redis 락·알림 릴레이까지 확인하려면 **비어 있는 테스트 전용**
Postgres와 Redis를 지정합니다 (DB 테스트가 스키마를 지웠다 다시 만듭니다):

```bash
docker run -d --rm --name qp-test-pg -e POSTGRES_USER=qp -e POSTGRES_PASSWORD=qp \
  -e POSTGRES_DB=qp -p 127.0.0.1:55433:5432 postgres:16-alpine
docker run -d --rm --name qp-test-redis -p 127.0.0.1:56379:6379 redis:7-alpine
QUANTPILOT_TEST_DATABASE_URL=postgresql+asyncpg://qp:qp@127.0.0.1:55433/qp \
QUANTPILOT_TEST_REDIS_URL=redis://127.0.0.1:56379/0 pytest -v   # 369 passed
```

Flutter 앱: `cd frontend && flutter analyze && flutter test` (40개, Flutter 3.44.0 / Dart 3.12 이상).

## 진행 현황

| 단계 | 내용 | 상태 |
|---|---|---|
| 인증 | JWT 기반 라우터 보호, CLI 계정 생성(`scripts/create_user.py`) | ✅ |
| 아키텍처 | 헥사고날(포트 & 어댑터) 전체 적용 | ✅ |
| 주문 실행 파이프라인 | `OrderExecutionFacade` — 리스크·포지션 한도 재확인/멱등성/브로커 호출/포지션 갱신 | ✅ |
| 전략 러너 | 활성 전략 동적 로드, 손절 평가, 종목당 활성 전략 1개 | ✅ |
| 시세 수집기 | 감시 종목 동적 로드 (활성 전략 기반) | ✅ |
| KIS 실연동 | 인증, 주문, 실시간 시세 WebSocket, 체결 확인 폴링(거부·취소·만료 처리) | ✅ (모의투자 앱키로 실제 검증 필요) |
| Upbit 실연동 | 인증, 주문, 체결 조회, 실시간 시세 WebSocket (live), paper는 시뮬레이션 체결 | ✅ (실계좌 미검증) |
| 실시간 알림·시세 | 주문 체결/거부/확인 필요 → 앱 알림줄, 시세 틱 → 실시간 시세 화면 (Redis Pub/Sub → API → `/ws/live`) | ✅ |
| 일일 손실 한도 | 전체 계좌 단위 서킷브레이커 (매도 체결마다 실현손익 누적, 한도 초과 시 kill switch 자동 발동) | ✅ |
| Kill switch 감사 로그 | 발동 사유를 Postgres에 영구 기록 (`GET /api/v1/risk/kill-switch/history`) | ✅ |
| 테스트 | 백엔드 369개 (DB·Redis 없이 304개 + Postgres·Redis 필요 65개), 장애 시나리오 7개 포함 / Flutter 40개 | ✅ |
| 백테스트 | `POST /api/v1/backtests`로 요청, `GET /api/v1/backtests`와 `/backtests/{id}`로 조회. 수익률, 최대 낙폭, 승률, 거래 목록, 단순 보유 비교. 앱은 전략 메뉴의 백테스트에서 실행하고 결과를 본다 | 완료 (코인만, 국내 주식은 과거 시세 미지원) |
| 관측성 | JSON 구조화 로그, 주문 지표(`/api/v1/metrics`) | ✅ |
| CI | GitHub Actions — 백엔드: ruff + import 스모크 + pytest (Postgres·Redis 서비스 포함), 프론트엔드: Flutter 3.44.0 고정 `analyze` + `test`, CodeQL(Python), Dependabot | ✅ |
| Live 모드 안전장치 | `TRADING_MODE=live`인데 기본 시크릿/빈 KIS 자격증명이면 모든 백엔드 프로세스가 기동 거부 | ✅ |
| 모의/실전 데이터 분리 | 포지션·미체결 주문·일일 손익을 모드별로 분리 (Alembic `c3f1a9d2e7b4`) | ✅ |

## 알려진 한계와 다음 계획

- KIS 체결 조회 TR(`get_order_fill_status`)은 공식 문서 기준으로 작성했고 실제 계좌로 검증하지 못했습니다.
  실전 전환 전에 모의투자 계좌로 먼저 확인해야 합니다 ([`docs/runbook.md`](./docs/runbook.md)).
- KIS 거부·취소 판단 필드(`rjct_qty`, `cncl_yn`, `cncl_cfrm_qty`)도 공식 문서 기준이며 실계좌로 확인하지 못했습니다.
  지난 거래일 미체결 주문은 다음 거래일 첫 폴링에서야 닫혀, 그 전까지는 그 종목을 막습니다.
- `unknown`/브로커 주문번호 없는 `pending` 주문은 자동으로 정리되지 않습니다. 증권사 주문 내역을 보고
  사람이 정리해야 해당 종목 주문이 다시 열립니다 (정리 방법은 runbook 4절).
- 한 종목에는 전략을 하나만 켤 수 있습니다. 포지션은 전략이 아니라 종목 단위입니다.
- paper 모드 코인 체결은 시세 캐시 최신가 기준 시뮬레이션이라 슬리피지가 없습니다. paper 성과는 실제보다 낙관적입니다.
- 체결 반영(주문 행 + 포지션)은 한 트랜잭션이지만, Redis 일일 손익 누적은 커밋 뒤라 그 사이 프로세스가 죽으면 그 매도의 실현손익이
  일일 합계에서 빠집니다 (일일 손실 한도가 늦게 걸릴 수 있음, ADR 0015).
- 알림·시세 틱은 Redis Pub/Sub이라 API가 재시작 중일 때 생긴 것은 유실됩니다 (주문 기록은 DB에 남음). 시세는 켜진 전략의 종목만 들어옵니다.
- 주문 지표는 Redis 해시라 Redis 데이터가 지워지면 0부터 다시 쌓이고, 지연은 평균(sum/count)만 있습니다.
- 앱은 증권사 잔고와 수량을 비교하지만 `positions`를 고치지는 않습니다. 앱이 주문한 적 없는 보유 종목은 비교하지 않습니다.
  앱이 거래하는 종목을 같은 계좌에서 직접도 사면 수량이 계속 달라 앱의 신규 매수가 멈춥니다.
- 잔고 조회의 응답 필드와 여러 쪽 조회는 공식 문서 기준이며 실제 계좌로 확인하지 못했습니다.
- 백테스트는 코인 전략만 됩니다. KIS 기간별 시세는 실계좌 앱키가 있어야 확인할 수 있어 구현하지 않았습니다.
- 백테스트는 봉 종가로 한 번씩 판단하고 러너는 틱마다 판단합니다. 봉 중간에 닿은 손절가는 놓치고, 이동평균도 틱이 아니라 봉으로
  계산하며, 슬리피지와 일일 손실 한도는 반영하지 않습니다. 결과가 실거래 성과를 뜻하지 않습니다.
- 매수 사이징은 `max_position_size` 전량을 한 번에 사는 단순 규칙입니다.
- Flutter `analyze`/`test`는 Docker `ghcr.io/cirruslabs/flutter:3.44.0`(Dart 3.12)에서 저장소 그대로 확인했습니다. Flutter 3.47 이상은
  `material.dart` 폐기 경고로 analyze가 실패해 `material_ui`로 옮겨야 합니다. 실제 기기 실행은 확인하지 않았고,
  브라우저(Edge)에서는 백테스트 화면만 확인했습니다.
- 모의투자 5거래일 연속 운영은 아직 하지 않았습니다. 절차는 [`docs/runbook.md`](./docs/runbook.md) 8절에 있습니다.
- 다음 단계 후보는 [`ARCHITECTURE.md`](./ARCHITECTURE.md) 8절을 참고하세요.

## 라이선스

[MIT](./LICENSE)
