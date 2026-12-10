# 거부되거나 당일 만료된 KIS 주문이 계속 `accepted`로 남아 그 종목 매매를 막았다

## 문제 (왜 중요했나)

미체결 주문이 있는 종목은 새 신호를 내지 않는다(중복 주문 방지). 그런데 KIS가 거부했거나 장 마감으로 만료된 주문이 최종 상태가
되지 않으면, 그 종목은 사람이 DB를 고칠 때까지 매매가 멈추고(손절·청산 매도 포함) 폴링 대상도 계속 쌓인다.

## 분석

- 원인
  - `backend/app/features/broker/kis/client.py:188` (수정 전 `b719800`): 조회 날짜가 항상 오늘 → 지난 거래일 주문은 결과가 비고
    `:220`에서 `accepted` 유지
  - `:228-233`: 체결 수량만 보고 상태를 정함. 거부·취소 필드를 보지 않아 체결 0이면 항상 `accepted`
  - `backend/app/features/trading/repository.py:57-70`: `has_open_order`가 `accepted`를 진행 중으로 보고 종목을 막음
- 재현: `httpx.MockTransport`로 `inquire-daily-ccld` 응답을 흉내 낸다 (거부 행, 취소 행, 지난 날짜의 미체결 행, 빈 응답).
- 대안 비교: [ADR 0013](../adr/0013-close-kis-orders-by-order-date.md)
- 선택: 주문 기록 날짜(KST)로 조회, 거부·취소·지난 거래일 잔량을 최종 상태로, 지난 날짜인데 주문이 없으면 `unknown`(사람 확인)

## 조치

- 커밋 `b14874d` (브랜치 `improve/phase2`, PR #13)
- `broker/base.py`(`ordered_at` 인자, `unknown` 상태), `broker/kis/client.py`, `trading/facade.py`, `trading/repository.py`(`list_pending`에서 `unknown` 제외)
- 테스트: `tests/features/test_kis_fill_status.py` 10개, `tests/db/test_trading_mode_db.py` 1개 추가

## 결과

| 입력 (오늘 = 2026-12-05 기준 실행) | 수정 전 상태 | 수정 후 상태 |
|---|---|---|
| 오늘 주문, `rjct_qty=10` | `accepted` | `rejected` |
| 오늘 주문, `cncl_yn=Y`, `cncl_cfrm_qty=10` | `accepted` | `cancelled` |
| 지난 거래일(12-04) 주문, 미체결 잔량 10 | `accepted` (오늘 날짜로 조회) | `cancelled` (12-04로 조회) |
| 지난 거래일 주문, 조회 결과 없음 | `accepted` | `unknown` |
| `test_kis_fill_status.py` | 10 failed | 10 passed |
| 거부·만료 주문만 있는 종목의 `has_open_order` (Postgres) | — | False |

측정 방법: 같은 모의 응답을 수정 전 커밋(`b719800`)과 수정 후 어댑터에 넣은 스크립트 출력, `has_open_order`는 Docker Postgres 16.
실제 KIS 응답의 필드값(거부·취소 시 `rjct_qty`/`cncl_yn`가 실제로 어떻게 오는지)은 실계좌·모의계좌로 확인하지 못했다 (미측정).
