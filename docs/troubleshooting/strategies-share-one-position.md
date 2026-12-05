# 같은 종목을 감시하는 전략들이 포지션 하나를 함께 썼다

## 문제 (왜 중요했나)

전략 A가 산 수량을 전략 B가 자기 청산 규칙이나 손절 기준으로 전부 팔 수 있었다. 손절 기준가도 두 전략의 매수가 섞인 평단이라,
어느 전략의 손절 비율도 의도대로 지켜지지 않았다.

## 분석

- 원인
  - `backend/app/features/trading/models.py:50` (수정 전 `b719800`): 포지션은 `(trading_mode, symbol)`당 하나
  - `backend/app/features/strategy/runner.py:56-62,68,117`: 전략마다 같은 종목 포지션을 읽고, 매도 수량은 그 포지션 전체
  - `backend/app/features/strategy/service.py:86-96`: 켜기 시 같은 종목의 다른 활성 전략을 확인하지 않음
- 재현: 같은 종목(`005930`) 전략 두 개 중 하나가 켜진 상태에서 다른 하나를 켠다.
- 대안 비교(전략별 포지션, DB 부분 유일 인덱스 등): [ADR 0011](../adr/0011-one-active-strategy-per-symbol.md)
- 선택: 켜기 API에서 409로 막고, 러너는 같은 종목 활성 전략이 둘 이상이면 그 종목을 평가하지 않는다.

## 조치

- 커밋 `c7a8c6b` (브랜치 `improve/phase2`, PR #13)
- `strategy/service.py`(`StrategySymbolConflictError`), `strategy/router.py`(409), `strategy/runner.py`(`_strategies_by_symbol`),
  Flutter `strategy_repository.dart`(주석)
- 테스트: `tests/features/test_strategy_service.py` 3개, `tests/features/test_strategy_runner.py` 1개

## 결과

| 지표 | 수정 전 | 수정 후 |
|---|---|---|
| 같은 종목에 켜진 전략이 있을 때 두 번째 전략 켜기 | 허용 (활성 전략 [1, 2]) | `StrategySymbolConflictError` → HTTP 409 (활성 [1]) |
| 러너가 같은 종목 활성 전략 2개를 만났을 때 | 둘 다 평가 | 그 종목은 평가하지 않음 + 오류 로그 |

측정 방법: 인메모리 저장소로 수정 전 커밋(`b719800`)과 수정 후 서비스를 같은 입력으로 실행한 출력, 러너는 단위 테스트.
