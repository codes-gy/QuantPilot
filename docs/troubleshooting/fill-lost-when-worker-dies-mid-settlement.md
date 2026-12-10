# 워커가 체결 반영 도중 죽으면 체결이 포지션에서 빠지거나 같은 수량을 다시 팔 수 있었음

## 문제(왜 중요했나)

체결 반영은 주문 행 커밋과 포지션 커밋이 따로였어요. 그 사이 워커가 죽으면(배포 재시작, OOM 등) 주문은 `filled`로
기록됐는데 포지션은 그대로 남았어요. 포지션은 손절·청산 판단과 매도 수량, 포지션 한도의 기준이라 이 불일치는 실제 돈과 직결돼요.

## 분석

- 원인: `backend/app/features/trading/repository.py`의 `record_fill_progress`·`update`·`upsert`가 각자 `commit()`.
  파사드(`trading/facade.py`)는 주문 행을 먼저 커밋하고 그다음 포지션을 썼어요.
- 재현(`backend/tests/db/test_fill_atomicity_db.py`, 실제 Postgres): 포지션 저장 중 `BaseException`(`_ProcessDied`)을 던져
  어떤 `except Exception`에도 잡히지 않게 하고, 세션은 커밋 없이 닫혀요(연결이 끊긴 프로세스와 같음). 실제 Celery task 조립(`tasks.py`)을 그대로 써요.
  - 폴링 경로: 다음 폴링이 주문 행을 이미 `filled`로 보고 지나가서 포지션이 생기지 않음
  - 즉시 체결 매도: 주문 `filled`, 포지션 10주 그대로 → 러너가 같은 10주를 다시 팔 수 있음
- 대안 비교: [ADR 0015](../adr/0015-settle-fills-in-one-transaction.md) (아웃박스, 커밋 순서 변경, `commit` 인자, 손익까지 DB)

## 조치

- `TradingUnitOfWork` 포트 + `SqlAlchemyTradingUnitOfWork`. 체결 반영 쓰기는 커밋하지 않고 파사드가 한 번에 커밋, 실패 시 롤백.
- 손익(Redis) 기록과 체결 알림은 커밋 뒤에만.
- 4차 PR(`improve/phase4`) `fix(trading): 체결 반영(주문 행 + 포지션)을 한 트랜잭션으로 확정`

## 결과

| 지표 | 수정 전 | 수정 후 |
|---|---|---|
| 폴링 중 종료 → 재시작 후 폴링한 뒤 포지션 | 없음 (체결 누락) | 10주 |
| 즉시 체결 매도 중 종료 → 주문 상태 / 포지션 | `filled` / 10주 (불일치) | `pending`(종목 차단) / 10주 |
| `test_fill_atomicity_db.py` | 2 failed | 2 passed |

측정 방법: 위 테스트를 Docker `postgres:16-alpine`에 대해 수정 전·후 코드로 실행한 출력.
남은 한계: 커밋 직후 Redis 손익 기록 전에 죽으면 그 매도의 실현손익이 일일 합계에서 빠져요 (ADR 0015 결과 절).
