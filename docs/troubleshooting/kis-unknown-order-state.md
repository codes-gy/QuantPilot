# KIS 네트워크 오류 뒤 접수 여부를 모르는 주문이 남고 다시 주문될 수 있었다

## 문제 (왜 중요했나)

KIS 주문 요청이 응답 대기 중 타임아웃되면, 주문은 실제로 접수됐을 수도 있다. 이 경우 같은 주문을 다시 보내면 실제 돈이
두 번 나간다. 수정 전에는 이런 오류가 분류되지 않은 채 주문이 `pending`으로 남았고, 10분 뒤에는 같은 종목 재매수를 막지
않았다. 문서는 `client_order_id`로 멱등성을 보장한다고 했지만 KIS에는 이 키가 전달되지 않는다.

## 분석

- 원인
  - `backend/app/features/broker/kis/client.py:79-96`: httpx 오류를 `BrokerAPIError`로 바꾸지 않고, 상태 코드 확인 전에
    `response.json()` 호출 → 타임아웃은 `httpx.ReadTimeout`, HTML 오류 페이지는 `JSONDecodeError`로 그대로 올라감.
  - `backend/app/features/trading/tasks.py:68-73`: 자동 재시도는 `BrokerAPIError`만 대상이라 위 오류는 재시도·기록 없이 끝남.
    파사드는 같은 `client_order_id`의 `pending` 주문을 브로커로 다시 보냄.
  - `backend/app/features/trading/repository.py:12-14,51-55`: 주문번호 없는 `pending`은 10분이 지나면 `has_open_order`에서 무시.
  - KIS order-cash 요청 본문에는 `client_order_id`를 실을 필드가 없음.
- 재현: `httpx.MockTransport`로 KIS 응답 대신 `ReadTimeout`/502 HTML을 돌려주고 `place_order`를 호출한다. 같은 `client_order_id`로
  파사드를 두 번 호출해 브로커 호출 횟수를 센다.
- 대안 비교: 모든 오류 재시도, 자동 대조, 10분 예외 유지 — [ADR 0004](../adr/0004-never-resend-unknown-orders.md)
- 선택: 확실한 미접수(`BrokerAPIError`)와 접수 여부 불명(`BrokerOrderStateUnknownError`)을 나누고, 불명은 `unknown`으로 남겨
  재전송하지 않으며 같은 종목 신규 주문을 막는다. 자동 재시도 제거.

## 조치

- 커밋 `560d431`, `e7f2beb` (브랜치 `improve/high-findings-docs`)
- `core/exceptions.py`(`BrokerOrderStateUnknownError`), `broker/kis/client.py`(오류 분류), `trading/facade.py`(`rejected`/`unknown` 기록,
  재전송 금지), `trading/models.py`(`OrderStatus.UNKNOWN`), `trading/repository.py`(10분 예외 제거), `trading/tasks.py`(자동 재시도 제거),
  Flutter `orders/domain/order.dart`·`orders_screen.dart`(`unknown` → '확인 필요')
- 정리 절차: [`docs/runbook.md`](../runbook.md) 4절
- 테스트: `backend/tests/features/test_kis_place_order.py`(11개), 파사드 테스트 6개, `test_trading_tasks.py`, Postgres 테스트 1개

## 결과

| 지표 | 수정 전 | 수정 후 |
|---|---|---|
| KIS `place_order` 응답 대기 중 `ReadTimeout` | `httpx.ReadTimeout` (분류 안 됨) | `BrokerOrderStateUnknownError` |
| KIS `place_order` 연결 실패 `ConnectError` | `httpx.ConnectError` (분류 안 됨) | `BrokerAPIError` |
| KIS `place_order` 502 + HTML 본문 | `json.JSONDecodeError` | `BrokerOrderStateUnknownError` |
| 같은 `client_order_id`로 타임아웃 주문 2회 제출 | 상태 `pending`, 브로커 호출 2회 | 상태 `unknown`, 브로커 호출 1회 |
| 1시간 전 주문번호 없는 `pending` 주문이 있는 종목의 `has_open_order` | False (재매수 가능) | True (차단) |
| `submit_order_task.autoretry_for` | `(BrokerAPIError,)` | 없음 |
| `test_kis_place_order.py` | 9 failed, 2 passed | 11 passed |

측정 방법: `httpx.MockTransport`와 인메모리 fake로 수정 전 커밋(`c17fa9a`)과 수정 후 코드를 같은 입력으로 실행한 출력,
`has_open_order`는 Docker `postgres:16-alpine`에서 측정. 실제 KIS 서버의 타임아웃·5xx 응답 형태는 확인하지 못했다 (미측정).
Flutter 변경은 Flutter가 설치되지 않아 빌드·테스트하지 못했다.
