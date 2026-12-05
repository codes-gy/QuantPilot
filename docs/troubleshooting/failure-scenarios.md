# 장애 시나리오 테스트 묶음: 네트워크 오류, 워커 재시작, 체결 폴링 중복

## 문제 (왜 중요했나)

자동매매는 정상 경로보다 장애 경로에서 돈을 잃는다. 개별 단위 테스트는 있었지만, "브로커 연결이 끊겼을 때 주문 경로 전체가 어떻게
끝나는가"를 한곳에서 확인할 수 있는 시나리오 테스트가 없었다. 이 묶음을 만들면서 폴링 루프의 실제 버그 하나를 찾았다.

## 분석

시나리오 테스트(`backend/tests/scenarios/test_failure_scenarios.py`)는 Celery task 함수(`trading/tasks.py`)부터 파사드, 저장소까지
실제 코드를 그대로 쓰고, DB 세션·Redis·브로커만 인메모리/스크립트 가짜로 바꾼다. 브로커는 호출마다 미리 정한 결과나 예외를 낸다.

| 분류 | 시나리오 | 기대 동작 (테스트로 확인) |
|---|---|---|
| 네트워크 오류 | 주문 전송 중 연결 실패(`BrokerAPIError`) | `rejected`, 같은 신호 키는 재전송 안 함, 다음 신호만 전송 |
| 네트워크 오류 | 응답 대기 중 타임아웃(`BrokerOrderStateUnknownError`) | `unknown`, 그 수량은 한도 계산에 계속 포함 |
| 네트워크 오류 | 체결 조회 중 `httpx.ConnectError` (주문 2개 중 1개) | 다른 주문은 이번 주기에 반영, 실패한 주문은 다음 주기에 반영 |
| 워커 재시작 | 주문을 `pending`으로 기록한 뒤 브로커 응답 전에 사망, Celery가 같은 task 재실행 | 브로커 호출 0회, `pending` 유지(사람 확인) |
| 워커 재시작 | 폴링 락을 쥔 채 사망 | TTL 전에는 건너뛰고, 만료 뒤에는 다시 실행 |
| 워커 재시작 | 전략 러너 재시작으로 쿨다운 기록 소실 | DB 기준 미체결 주문 확인이 재주문을 막음 |
| 체결 폴링 중복 | task 두 개가 같은 미체결 목록을 읽고 동시에 체결 확인 | 포지션 10 (한 번만 반영) |

발견한 버그: `backend/app/features/trading/tasks.py:151` (수정 전 `b719800`)의 체결 확인 루프는 `BrokerAPIError`만 잡았다.
KIS 어댑터의 체결 조회는 httpx 오류를 감싸지 않으므로, 한 주문에서 `httpx.ConnectError`가 나면 예외가 task 밖으로 나가
그 주기의 나머지 주문을 하나도 확인하지 못했다.

선택: 체결 조회는 읽기 전용이라 다음 주기에 다시 해도 안전하다. 루프에서 주문 단위로 예외를 기록하고 세션을 롤백한 뒤 다음 주문으로
넘어간다 (주문 *전송*은 반대로 재시도하지 않는다 — [ADR 0009](../adr/0009-never-resend-unknown-orders.md)).

## 조치

- 커밋 `38bcea5` (브랜치 `improve/phase2`, PR #13)
- `tests/scenarios/test_failure_scenarios.py` 7개, `tests/scenarios/conftest.py`, `trading/tasks.py`(주문 단위 예외 격리)
- 실제 인프라가 필요한 변형: `tests/db/test_fill_polling_race_db.py`(Postgres), `tests/features/test_poll_single_flight.py`·
  `tests/features/test_notification_relay.py`(Redis, `QUANTPILOT_TEST_REDIS_URL`)

## 결과

| 지표 | 수정 전 | 수정 후 |
|---|---|---|
| 체결 조회 중 `ConnectError`가 난 주기에 함께 확인된 다른 주문 | 0건 (task가 `httpx.ConnectError`로 실패) | 1건 반영, 실패한 주문은 다음 주기 반영 |
| 시나리오 테스트 | 없음 | 7 passed |

측정 방법: 시나리오 테스트를 루프 수정 전·후 코드로 실행한 출력 (수정 전 1 failed, 6 passed → 수정 후 7 passed).

실행:

```bash
cd backend
pytest tests/scenarios -v
# 실제 Postgres/Redis 변형까지 (비어 있는 테스트 전용 인스턴스만)
QUANTPILOT_TEST_DATABASE_URL=postgresql+asyncpg://qp:qp@127.0.0.1:55433/qp \
QUANTPILOT_TEST_REDIS_URL=redis://127.0.0.1:56379/0 pytest -v
```
