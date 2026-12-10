# merge 계획

2026-12-05 기준으로 열린 PR을 로컬 임시 브랜치에서 시험 merge한 결과예요 (push 안 함).
다시 확인하려면 `git fetch --all` 후 아래 순서대로 임시 브랜치에서 `git merge`를 해 보면 돼요.

## 열린 PR

| PR | 브랜치 → base | 내용 | 겹치는 파일 |
|---|---|---|---|
| #12 | `improve/high-findings-docs` → `main` | 실전 안전장치 H1~H4, 런북, ADR 0006~0009 | - |
| #13 | `improve/phase2` → `improve/high-findings-docs` | paper 코인 시뮬레이션, 체결 폴링 중복 방지, KIS 주문 종료, 알림 릴레이 | #12 위에 쌓임 |
| #14 (phase4) | `improve/phase4` → `improve/phase2` | 4차 과제(체결 반영 원자화, 시세 실시간, Flutter SDK, 관측성, 보안 자동화) | #13 위에 쌓임 |
| #10 | `chore/python-security-2026-11` → `main` | PyJWT 2.15.0, pytest 9.0.3, pytest-asyncio 1.3.0 | `backend/requirements.txt` |
| #8 | `dependabot/pip/backend/pyjwt-2.15.0` → `main` | PyJWT 2.15.0 | #10에 포함됨 |
| #9 | `dependabot/pip/backend/pytest-9.0.3` → `main` | pytest 9.0.3 (pytest-asyncio는 그대로) | #10에 포함됨 |
| #7 | `chore/dependabot` → `main` | `.github/dependabot.yml` | phase4가 같은 내용의 파일을 넣음 |
| #6 | `fix/advancement-2026-11` → `main` | UNKNOWN 대사, APP_ENV 시크릿 검사, kill switch 기본값·취소, Flutter CI 고정 | 우리 PR과 16개 파일 충돌 |
| #11 | `docs/agent-domain-docs` → `fix/advancement-2026-11` | CLAUDE.md, GLOSSARY.md, ADR 0001~0005 | #6 위에 쌓임 |

## 권장 순서

1. **#10** → 그 뒤 #8, #9는 닫기 (#10이 둘 다 포함하고, #9만 merge하면 pytest-asyncio 0.24가 pytest 9를 막아요).
2. **#7**
3. **#12 → #13 → phase4** 순서로. 쌓인 PR이라 **merge commit으로** 합쳐 주세요. squash하면 위 브랜치들이 같은 변경을
   다시 들고 있어서 충돌이 나요. 아래 PR이 merge되면 GitHub가 다음 PR의 base를 `main`으로 바꿔요.
4. **#6, #11**: 사람이 먼저 결정해야 해요 (아래 "#6 충돌" 참고).

## 시험 결과

| 단계 (main에서 차례로 merge) | 충돌 | 테스트 |
|---|---|---|
| #10 → #7 → #12 → #13 | 없음 | pytest 9.0.3 / pytest-asyncio 1.3.0 / PyJWT 2.15.0 venv, Docker Postgres 16 + Redis 7: **195 passed** |
| 위 + #6 | 16개 파일 | - (아래) |
| 위 + #11 | #6과 같은 16개 (#11이 #6 커밋을 포함) | - |
| main + #6 먼저, 그 위에 #12 | 14개 파일 | - |

환경: Windows 11, Python 3.12.7, 로컬 Docker.

## #6 충돌

충돌 파일: `ARCHITECTURE.md`, `README.md`, `backend/app/celery_app.py`, `backend/app/features/broker/kis/client.py`,
`backend/app/features/strategy/runner.py`, `backend/app/features/trading/facade.py`, `.../trading/models.py`,
`.../trading/ports.py`, `.../trading/repository.py`, `.../trading/tasks.py`, `backend/app/main.py`,
`backend/tests/features/test_order_execution_facade.py`, `backend/tests/features/test_strategy_runner.py`(둘 다 새로 추가),
`backend/tests/features/test_trading_service.py`, `frontend/lib/features/orders/domain/order.dart`,
`frontend/lib/features/orders/presentation/orders_screen.dart`.

두 PR이 같은 문제(응답 유실 시 중복 주문)를 **다른 규칙**으로 풀었어요. 줄 단위로 섞으면 안 되고, 한쪽 규칙을 골라야 해요.

| 항목 | 우리 PR (#12/#13) | #6 |
|---|---|---|
| 접수 여부 모름 | `unknown`으로 두고 사람이 정리할 때까지 그 종목 매매 정지 (ADR 0009) | 브로커 주문 내역에서 찾아 이어받고, 2분 안에 못 찾으면 `rejected`로 확정 후 새 신호에서 다시 주문 |
| 확실한 미접수 | `rejected` (자동 재시도 없음) | `pending`으로 되돌려 Celery 자동 재시도 |
| 예외 이름 | `BrokerOrderStateUnknownError` | `OrderOutcomeUnknownError` |
| 러너 포지션 한도 | 파사드(워커)에서 보유+미체결 매수로 확인 | 러너에서 주문 직전 보유 수량으로 확인 |
| paper 코인 | 시세 캐시로 시뮬레이션 체결 (#13) | paper 모드에서 코인 전략 평가 안 함 |

권장 해결:

- 위 표의 파일은 **우리 쪽을 기준으로** 두고, #6에서 우리 PR에 없는 것만 `main`(우리 PR merge 후) 기준의 새 PR로 옮기는 게 안전해요.
  - `APP_ENV`가 local/test가 아니면 paper 모드에서도 기본 `SECRET_KEY`를 거부 (`core/config.py`, `docker-compose.prod.yml`, `tests/core/test_config.py`)
  - KIS `find_order` 대사(선택). 들여오면 "2분 뒤 자동 rejected" 규칙을 ADR 0009와 맞춰야 해요 — 못 찾았다고 미접수로 확정하면 실제로는 접수된 주문을 다시 낼 수 있어요.
  - `docs/backtest-design.md`
- **kill switch 관련 변경(`KILL_SWITCH_DEFAULT` 연결, 비상 정지 시 미체결 주문 취소, `risk/guard.py`, `risk/router.py`)은 이 작업 범위 밖이라 검토하지 않았어요.** 사람이 따로 봐야 해요.
- #6의 Flutter CI 고정(3.47.9)은 phase4의 고정(3.44.0, 아래)과 겹쳐요. 한쪽만 남겨요.

## #11 (문서)

- #6 위에 쌓여 있어서, #6을 위처럼 다시 만들면 #11도 base를 바꿔야 해요.
- #11의 ADR 번호(0001~0005)와 겹치지 않도록 **우리 ADR은 0006부터** 쓰도록 바꿨어요 (#12: 0006~0009, #13: 0010~0014).
- #11의 `0004-unknown-orders-are-reconciled-not-resubmitted.md`는 #6의 자동 대사 규칙을 설명해요. #6을 들이지 않으면 우리 ADR 0009와 내용이 어긋나니 고치거나 빼야 해요.

## 배포 전 설정

| 언제 | 할 일 | 근거 |
|---|---|---|
| #12 배포 전 | Alembic `c3f1a9d2e7b4`(positions.trading_mode). live 주문 기록과 포지션이 함께 있으면 마이그레이션이 일부러 실패해요 — `docs/runbook.md` 1절대로 모드를 지정 | #12 |
| #12 배포 | 일일 손익 Redis 키가 `daily_pnl:{mode}:{날짜}`로 바뀌어 0부터 다시 쌓여요. 장중 배포 금지 | #12 |
| #12 배포 후 | 브로커 호출 결과를 모르는 주문은 `unknown`으로 남고 그 종목을 막아요. 정리 절차는 runbook 4절 | #12 |
| #13 배포 | API 프로세스가 Redis에 붙어 알림을 구독해요 (`REDIS_URL`). 알림은 Pub/Sub이라 API 재시작 중 알림은 유실돼요 | #13 |
| #13 배포 전 | KIS 체결 조회 필드(`rjct_qty`, `cncl_yn`, `cncl_cfrm_qty`, `tot_ccld_amt`)는 실계좌로 확인 안 됨 — paper 모드에서 매수→체결→매도를 먼저 확인 (runbook 2절) | #13 |
| #6을 들일 때 | 운영 `.env`의 `SECRET_KEY`가 `change-me`면 서비스가 뜨지 않아요 | #6 본문 |

phase4에서 추가되는 설정은 phase4 브랜치의 이 문서 아래쪽에 적어요.

## phase4 (`improve/phase4`) 추가 사항

시험 merge: `main` ← #10 ← #7 ← #12 ← #13 ← phase4 순서로 충돌 없음을 확인한 결과는 아래 "phase4 시험 결과"에 적어요.

| 언제 | 할 일 | 근거 |
|---|---|---|
| phase4 배포 | DB 마이그레이션 없음. 체결 반영 트랜잭션 변경은 코드만 바뀜 | ADR 0015 |
| phase4 배포 (선택) | 운영 `.env`에 `LOG_FORMAT=json` (없으면 기존 텍스트 로그) | ADR 0017 |
| phase4 배포 (선택) | `PRICE_RELAY_INTERVAL_SECONDS`(기본 0.5초) | ADR 0016 |
| phase4 배포 후 | `GET /api/v1/metrics`(로그인 필요)로 `orders_total{outcome="unknown"}` 확인 — runbook 7-1절 | ADR 0017 |
| phase4 merge 후 | `.github/dependabot.yml`은 #7과 같은 내용이라 둘 중 무엇을 먼저 merge해도 충돌하지 않아요. #7은 닫아도 돼요 | - |
| phase4 merge 후 | 프론트엔드 CI는 Flutter 3.44.0 고정. #6의 3.47.9 고정과 겹치면 하나만 남기고, 3.47 이상으로 올리려면 `material_ui` 이전이 먼저 필요 | troubleshooting/flutter-sdk-constraint-vs-toolchain.md |
| 저장소 설정 | secret scanning, push protection, private vulnerability reporting을 켰어요 (2026-12-05, `gh api`) | phase4 PR 본문 |

### phase4 시험 결과

| 단계 (main에서 차례로 merge) | 충돌 | 테스트 |
|---|---|---|
| #10 → #7 → #12 → #13 → phase4 | 없음 | pytest 9.0.3 / pytest-asyncio 1.3.0 / PyJWT 2.15.0 venv, Docker Postgres 16 + Redis 7: **217 passed** |
| 위 + #6 | 17개 파일 (위 16개 + `.github/workflows/frontend-ci.yaml`) | - |

`frontend-ci.yaml` 충돌은 Flutter 버전 고정(phase4 3.44.0 / #6 3.47.9)이 겹친 것이에요. 저장소 코드는 3.47 이상에서
`material.dart` 폐기 경고로 analyze가 실패하므로, `material_ui`로 옮기기 전까지는 3.44.0을 남기는 게 안전해요.
