# 주문 직전에 포지션 한도와 보유 수량을 다시 확인하지 않았다

## 문제 (왜 중요했나)

README는 "전략별 리스크 가드가 주문 제출 전 항상 재확인"한다고 했지만, 실제 주문을 내는 워커는 kill switch 외에는
아무 것도 확인하지 않았다. 러너의 한도 검사는 항상 통과했다. 한도 이상 매수나 보유보다 많은 매도가 그대로 브로커로
갈 수 있었다.

## 분석

- 원인
  - `backend/app/features/trading/facade.py:63-66`: 브로커 호출 전 확인은 `assert_can_trade()`(kill switch)뿐.
  - `backend/app/features/strategy/runner.py:94-97`: `check_position_size(strategy.max_position_size, strategy.max_position_size)` —
    같은 값끼리 비교해 항상 통과, 기존 보유 수량도 더하지 않음.
- 재현: 보유 10주, 한도 10주인 상태에서 파사드로 1주 매수 / 보유 3주에서 5주 매도를 요청한다.
- 대안 비교: 러너만 수정, 한도 불명 시 허용, 파사드에서 현재가 손절 재확인 — [ADR 0007](../adr/0007-refuse-buy-without-known-position-limit.md)
- 선택: 워커(파사드)에서 DB 기준으로 `보유 + 미체결 매수 + 이번 수량 <= 한도` 확인, 한도를 모르면 매수 거부,
  보유 초과 매도 거부. 손절은 러너의 매 틱 평가로 두고 문서 표현을 고침.

## 조치

- 커밋 `93573cc` (브랜치 `improve/high-findings-docs`)
- `facade.py`(`_assert_position_limits`), `ports.py`/`repository.py`(`open_buy_quantity`), `tasks.py`(실행 시점에 활성 전략 한도 조회),
  `runner.py`(보유 수량을 더해 사전 점검)
- 테스트: `backend/tests/features/test_order_execution_facade.py`에 6개 추가 (한도 불명 매수, 보유+요청 초과, 미체결+요청 초과,
  한도 이내 매수, 보유 초과 매도, 보유 없는 매도)

## 결과

| 지표 | 수정 전 | 수정 후 |
|---|---|---|
| 보유 10주·한도 10주에서 1주 매수 요청 | 접수, 브로커 호출 1회 | `RiskLimitExceededError`, 브로커 호출 0회 |
| 보유 3주에서 5주 매도 요청 | 접수, 브로커 호출 1회 | `RiskLimitExceededError`, 브로커 호출 0회 |
| 러너 한도 검사 `check_position_size(10, 10)` | 항상 통과 | 러너는 `보유 + 한도`와 비교 (지금은 포지션이 없을 때만 진입해 보유가 0이므로 실질 확인은 워커에서) |

측정 방법: 인메모리 fake 저장소와 가짜 브로커로 수정 전 커밋(`c17fa9a`)과 수정 후 코드의 `OrderExecutionFacade`를 같은 입력으로
호출한 출력. 실제 KIS 계좌로는 측정하지 않았다 (미측정).
