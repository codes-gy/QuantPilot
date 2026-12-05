# 전략 러너의 핵심 판단 로직에 테스트가 없었다

## 문제 (왜 중요했나)

`_evaluate_strategy`는 손절 우선 처리, 청산·진입 순서, 쿨다운과 미체결 주문 확인, 매도 수량을 결정한다. 실제 주문을 만드는
함수인데 단위 테스트가 없어서, 고치다 순서가 바뀌어도(예: 손절보다 매수가 먼저) 알아챌 방법이 없었다. 1차 점검에서 발견된
"항상 통과하는 포지션 한도 검사"도 테스트가 있었다면 바로 드러났을 문제였다.

## 분석

- 원인: `backend/app/features/strategy/runner.py:65-127` (수정 전 `b719800`)이 DB 세션·Celery task를 직접 불러 테스트하기 어려웠고,
  테스트 파일이 없었다.
- 죽은 검사: `runner.py:97-105` — 포지션이 없을 때만 진입하므로 `check_position_size(0 + 한도, 한도)`는 항상 통과.
  실제 한도 확인은 주문 직전 `OrderExecutionFacade`가 한다 ([ADR 0007](../adr/0007-refuse-buy-without-known-position-limit.md)).
- 선택: 러너의 조회 함수(`_current_position_qty_and_entry`, `_has_open_order`), `submit_order_task`, `_submit_guard`, `time.monotonic`을
  테스트에서 바꿔 DB·Redis·Celery 없이 판단만 검증한다. 죽은 검사는 지운다.

## 조치

- 커밋 `e4ea76e` (브랜치 `improve/phase2`, PR #13)
- `tests/features/test_strategy_runner.py` 12개(+ 종목 중복 1개는 별도 커밋 `c7a8c6b`), `strategy/runner.py`(죽은 검사 삭제)

## 결과

| 지표 | 수정 전 | 수정 후 |
|---|---|---|
| `_evaluate_strategy` 단위 테스트 | 0개 | 12개 (+ 종목 중복 1개) |
| 새 테스트 12개를 수정 전 러너 코드로 실행 | 12 passed | 12 passed |

측정 방법: 같은 테스트 파일을 수정 전 커밋(`b719800`) 작업본과 수정 후 코드에서 실행. 수정 전에도 통과한다는 것은 판단 로직
자체에는 버그가 없었다는 뜻이고, 이번 변경의 목적은 회귀 방지다.
검증 시나리오: 최대 수량 매수, 신호 없음, 피라미딩 없음, 손절 전량 매도, 손절이 매수 조건보다 우선, 청산 전량 매도, 보유 유지,
미체결 주문 시 제출 안 함(매수·손절), 매수 쿨다운, 매수 쿨다운이 손절을 늦추지 않음, 손절 후 재진입 대기.
