# 겹쳐 도는 체결 확인 폴링이 같은 체결을 두 번 반영할 수 있었다

## 문제 (왜 중요했나)

체결 확인 폴링이 겹치면 같은 체결이 포지션과 실현손익에 두 번 더해진다. 포지션이 실제보다 크면 손절·청산 매도가 보유량보다
많이 나가거나(브로커 거부) 한도 계산이 틀어지고, 실현손익이 두 배로 쌓이면 일일 손실 한도 판단이 틀어진다.

## 분석

- 원인
  - `backend/app/celery_app.py:23-26`: `poll_pending_order_fills`를 10초마다 실행
  - `docker-compose.yml:75`: 워커 `--concurrency=4` — 앞 폴링이 10초를 넘기면 다음 폴링이 다른 워커 프로세스에서 동시에 돈다
  - `backend/app/features/trading/facade.py:187-193` (수정 전 `b719800`): 각자 읽은 `filled_quantity`로 신규 체결분을 계산하고
    무조건 `update` → 둘 다 `_settle_fill`
- 재현: Docker `postgres:16-alpine`에 `accepted` 주문 하나를 넣고, 세션 두 개로 `poll_and_apply_fill`을 `asyncio.gather`로 동시에 실행.
  가짜 브로커는 두 폴링이 모두 주문을 읽은 뒤에야(`asyncio.Barrier(2)`) "10주 체결"을 응답한다.
- 대안 비교: [ADR 0012](../adr/0012-single-flight-fill-poll-with-conditional-update.md)
- 선택: Redis 단일 실행 락(1차) + 주문 행 조건부 UPDATE(2차, 갱신에 성공한 쪽만 반영)

## 조치

- 커밋 `c22af1f` (브랜치 `improve/phase2`, PR #13)
- `trading/ports.py`·`repository.py`(`record_fill_progress`), `trading/facade.py`, `trading/tasks.py`(`_poll_pending_order_fills_single_flight`)
- 테스트: `tests/features/test_order_execution_facade.py`(겹침 1개), `tests/features/test_poll_single_flight.py`(4개, 1개는 실제 Redis),
  `tests/db/test_fill_polling_race_db.py`(Postgres 2개), `tests/scenarios/test_failure_scenarios.py`(task 경로 1개)

## 결과

| 지표 | 수정 전 | 수정 후 |
|---|---|---|
| 인메모리: 겹친 폴링 2개 뒤 포지션 (10주 체결) | 20 | 10 |
| Postgres: 겹친 매수 체결 폴링 2개 | 두 번째가 `uq_positions_trading_mode_symbol` 위반(IntegrityError) | 포지션 10, 주문 `filled` |
| Postgres: 겹친 매도 체결 폴링 2개 (보유 30, 평단 60,000, 체결가 70,000) | 실현손익 200,000원 기록 | 100,000원 기록, 포지션 20 |
| 앞 폴링이 도는 중 시작한 폴링 | 그대로 실행 | 건너뜀 (반환 0), 끝나면 락 해제 |

측정 방법: 위 테스트를 수정 전 `facade.py`와 수정 후 코드로 각각 실행한 출력. Postgres 16(alpine)·Redis 7(alpine)은 로컬 Docker
컨테이너(Windows 11 호스트). 실제 운영에서 폴링 한 번이 10초를 넘는 빈도는 미측정.
