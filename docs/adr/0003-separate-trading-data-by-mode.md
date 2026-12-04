# 0003. 포지션·주문 조회·일일 손익을 trading_mode로 나누고, 기존 포지션의 모드는 추측하지 않는다

- 상태: 제안됨 (PR 리뷰 대기)
- 날짜: 2026-12-04

## 맥락

`Position`에는 `trading_mode`가 없고 `symbol`이 유일했다 (`backend/app/features/trading/models.py:43-51`).
`has_open_order`, `list_pending`도 모드로 거르지 않았다 (`repository.py:33-59`). 같은 DB를 둔 채
`TRADING_MODE`를 live로 바꾸면 러너가 모의 포지션을 보고 실전 매도를 내거나(`runner.py:56-62,113`), 체결 폴링이
모의 주문번호를 실전 KIS로 조회할 수 있었다. 일일 손익 Redis 키(`risk/redis_repository.py:26-29`)도 공용이었다.
`orders`에는 이미 `trading_mode`가 기록되고 있었다.

## 결정

- `positions.trading_mode`를 추가하고 유일 제약을 `(trading_mode, symbol)`로 바꾼다 (Alembic `c3f1a9d2e7b4`).
- `SqlAlchemyOrderRepository`/`SqlAlchemyPositionRepository`는 `trading_mode`를 **필수** 생성자 인자로 받고, 모든 조회를
  그 모드로 거른다. 모르는 값이면 `ValueError`, 다른 모드의 포지션을 쓰려 하면 거부한다.
- 일일 손익 키를 `daily_pnl:{mode}:{KST 날짜}`로 나눈다.
- 마이그레이션은 기존 `positions` 행의 모드를 추측하지 않는다.
  - live 주문 기록이 없거나 포지션이 없으면 `paper`로 붙인다.
  - live 주문 기록과 포지션이 함께 있으면 실패하고, 운영자가 `-x existing_positions_mode=paper|live`로 지정한다.
  - 되돌리기는 같은 종목이 두 모드에 다 있으면 거부한다.

## 검토한 대안

| 대안 | 장점 | 단점 | 고르지 않은 이유 |
|---|---|---|---|
| 모드마다 다른 DB 사용 (운영 규칙으로만) | 코드 변경 없음 | 사람이 잊으면 그대로 섞임, 기존 단일 DB 사용자에게 효과 없음 | 코드가 보장하지 않음 |
| 기존 포지션을 무조건 `paper`로 표시 | 마이그레이션이 항상 성공 | 실전으로 돌던 DB라면 실전 보유 종목이 live에서 사라져 손절이 빠짐 | 잘못 붙였을 때 손실 위험 |
| 주문 이력으로 종목별 모드 추론 | 자동 | 한 종목이 두 모드에 다 있으면 여전히 모호, 로직이 복잡 | 모호한 경우를 결국 사람이 봐야 함 |
| 저장소 모드 인자를 선택(기본값 paper) | 호출부 변경이 적음 | 조립 코드가 모드를 빠뜨리면 live에서 paper 데이터를 읽음 | 실수가 조용히 지나감 |
| 모드 필수 저장소 + 모호하면 마이그레이션 거부 (채택) | 섞일 수 있는 경로를 코드로 막고, 모호할 때 멈춤 | 일부 운영자는 마이그레이션 때 수동 판단이 필요 | — |

## 결과

- 운영 compose의 `migrate`가 실패하면 나머지 서비스가 뜨지 않는다 (`depends_on: service_completed_successfully`).
  업그레이드 절차는 `docs/runbook.md` 1절.
- 업그레이드 당일의 일일 손익 누적은 새 키(`daily_pnl:paper:<날짜>` 등)에서 0부터 다시 시작한다.
  옛 키(`daily_pnl:<날짜>`)는 TTL(2일) 뒤 사라진다. 장중 배포를 피하면 영향이 없다.
- 대시보드의 주문·포지션 조회는 현재 모드의 데이터만 보여준다.
