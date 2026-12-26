# 0009. 접수 여부를 모르는 주문은 다시 보내지 않고 `unknown`으로 남겨 같은 종목 주문을 막는다

- 상태: 제안됨 (PR 리뷰 대기)
- 날짜: 2026-12-04

## 맥락

KIS `place_order`는 httpx 타임아웃·연결 오류를 `BrokerAPIError`로 바꾸지 않고, 상태 코드를 확인하기 전에
`response.json()`을 불렀다 (`backend/app/features/broker/kis/client.py:79-96`). 이런 오류는 Celery 재시도도
기록도 되지 않고(`trading/tasks.py:68-73`), 주문은 `broker_order_id` 없이 `pending`으로 남았다.
`has_open_order`는 10분 지난 `pending`을 무시해(`repository.py:12-14,51-55`) 실제로 접수됐을 수 있는 주문이 있어도
같은 종목을 다시 매수할 수 있었다. KIS order-cash에는 우리 `client_order_id`를 실을 필드가 없어
브로커 쪽 멱등성도 성립하지 않는다.

## 결정

- 오류를 두 종류로 나눈다.
  - `BrokerAPIError`: 접수되지 않은 게 확실함 — 연결 실패(`ConnectError`, `ConnectTimeout`, `PoolTimeout`),
    토큰/헤더 준비 실패, KIS가 `rt_cd != "0"`으로 거부.
  - `BrokerOrderStateUnknownError`(새로 추가, `BrokerAPIError`와 상속 관계 없음): 요청이 닿았을 수 있음 —
    그 밖의 httpx 오류(응답 대기 중 타임아웃 등), JSON이 아닌 응답, `rt_cd` 없는 응답, 주문번호 없는 성공 응답.
- 파사드는 첫 번째를 `rejected`, 두 번째와 예상 못 한 예외를 `unknown`으로 기록하고 예외를 올린다.
  어댑터가 전송 전에 던지는 `RiskLimitExceededError`, `NotImplementedError`(Upbit paper)는 `rejected`.
- 같은 `client_order_id`는 상태와 무관하게(`pending` 포함) 다시 보내지 않는다.
- `submit_order_task`의 자동 재시도(`autoretry_for=(BrokerAPIError,)`)를 없앤다.
  확실히 실패한 주문은 다음 신호가 새 `client_order_id`로 다시 판단한다.
- `has_open_order`의 10분 예외를 없앤다. `pending`/`unknown`은 사람이 정리할 때까지 같은 종목 신규 주문을 막고,
  포지션 한도 계산에도 들어간다. 정리 절차는 `docs/runbook.md` 4절.

## 검토한 대안

| 대안 | 장점 | 단점 | 고르지 않은 이유 |
|---|---|---|---|
| 모든 httpx 오류를 `BrokerAPIError`로 바꿔 Celery 재시도 | 일시 장애에 자동 복구 | 응답만 못 받은 주문을 다시 보내 중복 주문 | 실제 돈이 두 번 나갈 수 있음 |
| `unknown`이면 KIS 당일 주문 조회로 자동 대조 | 사람 개입 없이 정리 | 시각·종목·수량만으로 우리 주문을 확정하기 어렵고, 체결 조회 TR이 아직 실계좌로 검증되지 않음 | 잘못 대조하면 더 위험 |
| 10분 예외 유지 | 막힌 종목이 저절로 풀림 | 접수된 주문이 있어도 재매수 가능 | 이번 문제의 원인 |
| 재전송 금지 + `unknown`으로 종목 차단 (채택) | 중복 주문 경로가 없음 | 일시 장애 뒤 그 종목은 사람이 정리할 때까지 매매가 멈춤, 연결 실패도 즉시 재시도하지 않음 | — |

## 결과

- 결과 불명 주문은 로그에 `outcome UNKNOWN at broker`로 남고, 해당 종목의 다음 주문은 막힌다.
- 워커가 브로커 호출 도중 죽어 남은 `pending`도 같은 방식으로 막힌다 (1GB 서버의 메모리 상한 재시작 포함).
- Flutter 주문 상태에 `unknown`(확인 필요)을 추가했다. 이전 앱은 모르는 상태값에서 예외를 던지므로 앱도 함께 갱신해야 한다.
- Upbit 어댑터의 `identifier` 조회는 재전송이 아니라, 응답이 불확실한 주문이 실제로 접수됐는지 확인하는 데 쓴다
  (2026-12-27, [ADR 0019](./0019-check-and-record-orders-under-symbol-lock.md)).
