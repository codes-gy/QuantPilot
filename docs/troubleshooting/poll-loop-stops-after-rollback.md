# 체결 확인 폴링이 한 주문 오류 뒤 rollback 하면서 나머지 주문 확인을 멈췄음

## 문제(왜 중요했나)

2차 PR(#13)은 폴링 중 예상 못 한 오류가 나면 `db.rollback()` 후 다음 주문으로 넘어가게 고쳤어요
([장애 시나리오 기록](./failure-scenarios.md)). 그런데 실제 DB에서는 rollback 직후 다음 주문을 읽다가 루프 전체가 멈췄어요.
한 주문의 일시적 오류 때문에 다른 주문의 체결이 포지션·손익에 늦게 반영되면 손절·한도 판단이 틀어져요.

## 분석

- 원인: SQLAlchemy `Session.rollback()`은 `expire_on_commit` 설정과 무관하게 세션의 모든 객체를 만료시켜요.
  `backend/app/features/trading/tasks.py`의 루프는 미리 읽어 둔 `Order` 객체 목록을 돌았고, rollback 뒤 다음 주문의
  `order.asset_class`를 읽는 순간 비동기 세션에서 지연 로딩이 일어나 `sqlalchemy.exc.MissingGreenlet`이 났어요.
- 메모리 저장소로 돌린 시나리오 테스트(`tests/scenarios`)에서는 객체가 만료되지 않아 드러나지 않았어요.
- 재현: `backend/tests/db/test_poll_loop_after_rollback_db.py` — 주문 2개 중 첫 주문의 체결 조회가 `RuntimeError`.
- 선택: 객체 대신 `client_order_id` 목록을 들고 돌며 주문마다 다시 읽어요. 다시 읽으면 만료된 객체도 새 값으로 채워져요.

## 조치

- 2차 PR 브랜치(`improve/phase2`) `fix(trading): 폴링 중 한 주문 오류 뒤 rollback이 나머지 주문 확인을 멈추던 문제 수정` (4차 리뷰에서 발견)
- 4차 PR에서는 파사드도 실패 시 롤백하므로, 예외 처리 로그는 미리 꺼내 둔 `client_order_id`만 써요.

## 결과

| 지표 | 수정 전 | 수정 후 |
|---|---|---|
| 첫 주문 오류 뒤 두 번째 주문 체결 조회 | 안 됨 (`MissingGreenlet`) | 됨, 포지션 10주 반영 |
| `test_poll_loop_after_rollback_db.py` | 1 failed | 1 passed |

측정 방법: Docker `postgres:16-alpine`에 대해 수정 전·후 코드로 테스트를 실행한 출력.
