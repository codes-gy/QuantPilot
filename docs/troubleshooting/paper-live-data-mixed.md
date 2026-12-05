# 포지션과 미체결 주문이 paper/live 모드로 나뉘지 않았다

## 문제 (왜 중요했나)

README·ARCHITECTURE는 "모의/실전 완전 분리"라고 했지만, 분리된 것은 브로커 자격증명뿐이었다. 같은 DB를 둔 채
`TRADING_MODE`를 live로 바꾸면 모의 포지션을 근거로 실전 매도 주문이 나가거나, 체결 폴링이 모의 주문번호를 실전 KIS로
조회할 수 있었다. 일일 손익도 모의와 실전이 한 키에 섞였다.

## 분석

- 원인
  - `backend/app/features/trading/models.py:43-51`: `Position`에 `trading_mode` 없음, `symbol` 단독 유일.
  - `backend/app/features/trading/repository.py:33-59`: `list_pending`, `has_open_order`가 모드로 거르지 않음.
  - `backend/app/features/strategy/runner.py:56-62,113`: 러너가 모드 구분 없는 포지션으로 매도 수량을 정함.
  - `backend/app/features/risk/redis_repository.py:26-29`: `daily_pnl:{날짜}` 키를 모드 공용으로 사용.
- 재현: Postgres에 paper 포지션 100주와 paper 미체결 주문(주문번호 `P:1`)을 넣고, 실전 모드로 저장소를 조회한다.
- 대안 비교: 모드별 DB 운영 규칙, 기존 행 무조건 paper, 주문 이력 추론, 선택 인자 — [ADR 0008](../adr/0008-separate-trading-data-by-mode.md)
- 선택: `positions.trading_mode` + `(trading_mode, symbol)` 유일, 저장소 생성자에 모드 필수, Redis 키 분리.
  기존 포지션의 모드는 추측하지 않고, 모호하면 마이그레이션을 거부한다.

## 조치

- 커밋 `1eaf862` (브랜치 `improve/high-findings-docs`)
- Alembic `backend/alembic/versions/c3f1a9d2e7b4_positions_trading_mode.py`
  - 업그레이드: live 주문 기록 + 기존 포지션이 있으면 거부 → `alembic -x existing_positions_mode=paper|live upgrade head`
  - 되돌리기: 같은 종목이 두 모드에 다 있으면 거부
- 조립 지점(runner, tasks, trading/risk router)이 `settings.trading_mode`를 저장소에 넘김
- 테스트: `backend/tests/features/test_trading_mode_separation.py`(DB 불필요), `backend/tests/db/test_trading_mode_db.py`(Postgres 필요)

## 결과

| 지표 | 수정 전 | 수정 후 |
|---|---|---|
| live 저장소로 조회한 paper 포지션(005930, 100주) | 100주가 보임 | 없음(`None`) |
| live 체결 폴링 대상(`list_pending`)에 paper 주문 `P:1` | 포함 | 제외 |
| live `has_open_order`가 paper 미체결 주문에 반응 | True | False |
| 일일 손익 Redis 키 | `daily_pnl:<날짜>` (공용) | `daily_pnl:paper:<날짜>` / `daily_pnl:live:<날짜>` |
| live 주문 기록 + 기존 포지션이 있는 DB에서 `alembic upgrade head` | (해당 마이그레이션 없음) | 실패, 스키마 변경 없음(롤백). `-x existing_positions_mode=live` 지정 시 성공 |
| `alembic check` (모델과 마이그레이션 차이) | — | `No new upgrade operations detected.` |
| 모드 분리 테스트 (단위 + Postgres) | 14 failed, 1 passed | 전부 통과 |

측정 방법: Docker `postgres:16-alpine` 컨테이너에 스키마를 만들고, 수정 전 커밋(`c17fa9a`)과 수정 후 코드의 저장소로 같은 데이터를
조회한 출력과 `pytest tests/db tests/features/test_trading_mode_separation.py` 출력. 실제 운영 DB 데이터로 마이그레이션을 돌려
보지는 않았다 (미측정).
