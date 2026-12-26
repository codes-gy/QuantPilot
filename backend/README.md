# QuantPilot Backend

FastAPI 기반 백엔드. 구조와 설계 배경은 저장소 루트의 `ARCHITECTURE.md`를 참고하세요.

## 로컬 실행 (Docker Compose)

```bash
cp .env.example .env   # KIS/Upbit 자격증명 등 채워넣기
docker compose up --build
```

- API: http://localhost:8000 (`/health`로 상태 확인)
- API 문서: http://localhost:8000/docs

## 서비스 구성

`api`, `ingestor`(시세 수집), `strategy-runner`(전략 평가), `celery-worker`(주문 실행),
`celery-backtest-worker`(백테스트 실행, 운영 구성에서는 `COMPOSE_PROFILES=backtest`일 때만),
`celery-beat`(정기 작업), `postgres`, `redis` — 각 역할은 `ARCHITECTURE.md` 3절 참고.

## 사용자 계정 생성

공개 회원가입 엔드포인트는 없다 (개인용 프로젝트라 외부에 노출하지 않기 위함).
마이그레이션 적용 후 CLI로 최초 계정을 생성한다:

```bash
docker compose exec api python -m scripts.create_user user@example.com
```

이후 `/auth/login`으로 로그인해 발급받은 JWT를 `Authorization: Bearer <token>` 헤더로
사용한다. `/health`, `/auth/login`을 제외한 모든 REST 엔드포인트와 `/ws/live`(쿼리
파라미터 `?token=<access_token>`)가 이 토큰을 요구한다.

## 마이그레이션

```bash
docker compose exec api alembic revision --autogenerate -m "message"
docker compose exec api alembic upgrade head
```

## 테스트

```bash
docker compose exec api pytest
```

`tests/db`(마이그레이션·저장소 모드 필터)는 `QUANTPILOT_TEST_DATABASE_URL`에 **비어 있는 테스트 전용** Postgres를
지정했을 때만 실행됩니다. 테스트가 스키마를 지웠다 다시 만들므로 개발/운영 DB를 넣지 마세요.
폴링 락·알림 릴레이를 실제 Redis로 확인하는 테스트 3개는 `QUANTPILOT_TEST_REDIS_URL`을 지정했을 때만 실행됩니다.
장애 시나리오 테스트(네트워크 오류, 워커 재시작, 체결 폴링 중복)는 `tests/scenarios/`에 있고 외부 서비스 없이 돕니다.
실행 예시는 루트 [`README.md`](../README.md)의 "테스트 실행 방법"을 참고하세요.

## 기존 DB 업그레이드 주의 (Alembic `c3f1a9d2e7b4`)

포지션을 paper/live로 나누는 마이그레이션은 기존 `positions` 행의 모드를 추측하지 않습니다. live 주문 기록과
기존 포지션이 함께 있으면 실패하고, 확인 후 `alembic -x existing_positions_mode=paper|live upgrade head`로 직접
지정해야 합니다. 절차는 [`docs/runbook.md`](../docs/runbook.md) 1절.
