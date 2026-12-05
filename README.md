# QuantPilot

> 실시간 시세로 전략을 평가해 KIS(국내 주식) 주문까지 자동으로 내는 1인용 자동매매 백엔드 + Flutter 앱.
> 주문 직전 리스크 재확인, 모의/실전 데이터 분리, 결과 불명 주문 재전송 금지를 백엔드 테스트 129개(Postgres 포함)로 확인합니다.

<!-- TODO: 시연 GIF/스크린샷 경로가 생기면 여기에 추가 (현재 저장소에 없음) -->

시장을 실시간 감시하고, 설정한 전략에 맞춰 자동으로 주식(추후 코인)을 매매해 주는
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

## 특징

- **모의/실전 분리**: `TRADING_MODE`(paper/live) 하나로만 전환, 자격증명도 분리 보관. 포지션·주문
  조회·일일 손익도 현재 모드의 데이터만 읽고 씁니다 (같은 DB를 써도 모의 포지션으로 실전 주문이 나가지 않음)
- **Live 모드 기동 안전장치**: 실전 모드인데 기본 시크릿 키나 빈 KIS 자격증명이면 api, celery-worker,
  celery-beat, strategy-runner, ingestor 모두 기동 자체를 거부
- **비상 정지(kill switch)**: 버튼 한 번으로 모든 신규 주문 즉시 차단
- **포지션 한도/손절**: 포지션 한도(보유 수량 + 미체결 매수 + 이번 주문)는 주문 직전 워커가 DB 기준으로
  다시 확인하고, 한도를 모르면 매수를 거부합니다. 손절은 전략 러너가 매 틱 평가해 매도 신호를 냅니다
- **결과 불명 주문 보호**: 브로커 응답을 못 받은 주문은 다시 보내지 않고 `unknown`으로 남겨, 사람이
  확인할 때까지 같은 종목 신규 주문을 막습니다
- **헥사고날 아키텍처(포트 & 어댑터)**: 도메인 로직이 DB·Redis·브로커 API 등 인프라를
  직접 알지 않도록 각 기능이 `ports.py`(인터페이스) + 어댑터 + 서비스 구조로 분리됨
- **자산군 확장 가능 구조**: 브로커 어댑터가 공용 인터페이스로 설계돼 있어 KIS(국내주식)
  외 거래소(Upbit 등) 추가가 용이함

## 기술 스택과 고른 이유

| 영역 | 구성 | 고른 이유 |
|---|---|---|
| 백엔드 | FastAPI, SQLAlchemy(async) + Alembic, PostgreSQL, JWT(pyjwt) + passlib | 브로커 REST/WS 호출이 대부분 I/O 대기라 async 스택으로 통일. 스키마 변경은 Alembic으로 추적 |
| 작업 큐 | Celery + Redis | 주문 실행처럼 짧고 부수효과가 있는 작업을 큐잉하기 위해 (ARCHITECTURE.md 3절) |
| 상시 프로세스 | asyncio 프로세스 (ingestor, strategy-runner) | WebSocket 상시 연결과 pub/sub 반응형 루프는 Celery task 단위에 맞지 않음 (ARCHITECTURE.md 3절) |
| 상태 저장 | Redis (시세 캐시, pub/sub, 일일 손익) | 틱 단위로 읽고 쓰는 값을 DB 왕복 없이 처리 |
| 프론트엔드 | Flutter, Riverpod(상태관리/DI), Dio(REST), WebSocket, fl_chart | 한 코드로 Windows/웹/모바일 화면 |
| 인프라 | Docker Compose (api, ingestor, strategy-runner, celery-worker, celery-beat, postgres, redis) | 개발 PC와 1GB 서버에서 같은 구성으로 실행 |
| 1차 연동 브로커 | 한국투자증권 KIS Developers (국내 주식) | 모의투자 서버·자격증명이 별도로 있어 paper 모드 검증이 가능 |
| 2차 연동 예정 | Upbit (코인) | |

## 구조

```
backend/app/
├── core/        # config(TRADING_MODE, 기동 검사), security, logging, exceptions
├── db/          # SQLAlchemy session, Redis client
├── ws/          # Flutter 앱 실시간 릴레이
└── features/    # account, broker(kis/upbit), market_data, strategy, trading, risk, notification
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
설계되어 있어, 테스트에서는 인메모리 fake로 대체합니다). 이 경우 Postgres가 필요한 `tests/db`는
건너뜁니다 (121 passed, 8 skipped).

마이그레이션과 저장소의 모드 필터까지 확인하려면 **비어 있는 테스트 전용** Postgres를 지정합니다
(테스트가 스키마를 지웠다 다시 만듭니다):

```bash
docker run -d --rm --name qp-test-pg -e POSTGRES_USER=qp -e POSTGRES_PASSWORD=qp \
  -e POSTGRES_DB=qp -p 127.0.0.1:55433:5432 postgres:16-alpine
QUANTPILOT_TEST_DATABASE_URL=postgresql+asyncpg://qp:qp@127.0.0.1:55433/qp pytest -v   # 129 passed
```

## 진행 현황

| 단계 | 내용 | 상태 |
|---|---|---|
| 인증 | JWT 기반 라우터 보호, CLI 계정 생성(`scripts/create_user.py`) | ✅ |
| 아키텍처 | 헥사고날(포트 & 어댑터) 전체 적용 | ✅ |
| 주문 실행 파이프라인 | `OrderExecutionFacade` — 리스크·포지션 한도 재확인/멱등성/브로커 호출/포지션 갱신 | ✅ |
| 전략 러너 | 활성 전략 동적 로드, 손절/포지션 한도 실연결 | ✅ |
| 시세 수집기 | 감시 종목 동적 로드 (활성 전략 기반) | ✅ |
| KIS 실연동 | 인증, 주문, 실시간 시세 WebSocket, 체결 확인 폴링 | ✅ (모의투자 앱키로 실제 검증 필요) |
| Upbit 실연동 | 인증, 주문, 실시간 시세 WebSocket | ⬜ |
| 일일 손실 한도 | 전체 계좌 단위 서킷브레이커 (매도 체결마다 실현손익 누적, 한도 초과 시 kill switch 자동 발동) | ✅ |
| Kill switch 감사 로그 | 발동 사유를 Postgres에 영구 기록 (`GET /api/v1/risk/kill-switch/history`) | ✅ |
| 테스트 | 백엔드 129개 (DB 없이 121개 + Postgres 필요 8개) | ✅ |
| CI | GitHub Actions — ruff lint + import 스모크 테스트 + pytest (`backend/` 변경 시, Postgres 테스트는 건너뜀) | ✅ |
| Live 모드 안전장치 | `TRADING_MODE=live`인데 기본 시크릿/빈 KIS 자격증명이면 모든 백엔드 프로세스가 기동 거부 | ✅ |
| 모의/실전 데이터 분리 | 포지션·미체결 주문·일일 손익을 모드별로 분리 (Alembic `c3f1a9d2e7b4`) | ✅ |

## 알려진 한계와 다음 계획

- KIS 체결 조회 TR(`get_order_fill_status`)은 공식 문서 기준으로 작성했고 실제 계좌로 검증하지 못했습니다.
  실전 전환 전에 모의투자 계좌로 먼저 확인해야 합니다 ([`docs/runbook.md`](./docs/runbook.md)).
- `unknown`/브로커 주문번호 없는 `pending` 주문은 자동으로 정리되지 않습니다. 증권사 주문 내역을 보고
  사람이 정리해야 해당 종목 주문이 다시 열립니다 (정리 방법은 runbook 4절).
- 앱은 증권사 잔고를 `positions`에 동기화하지 않습니다. 실전 계좌에 이미 있던 보유 종목은 앱이 모릅니다.
- 매수 사이징은 `max_position_size` 전량을 한 번에 사는 단순 규칙입니다.
- Flutter 앱의 주문 상태에 `unknown`(확인 필요)을 추가했지만, 이 변경은 Flutter 빌드/테스트로 확인하지 못했습니다.
- 다음 단계 후보는 [`ARCHITECTURE.md`](./ARCHITECTURE.md) 8절을 참고하세요.

## 라이선스

[MIT](./LICENSE)
