# 0013. KIS 체결 조회는 주문 날짜로 하고, 거부·취소·지난 거래일 잔량은 최종 상태로 닫는다

- 상태: 제안됨 (PR 리뷰 대기)
- 날짜: 2026-12-05

## 맥락

`KISBrokerAdapter.get_order_fill_status`는 항상 오늘 날짜로 `inquire-daily-ccld`를 조회했고, 응답의 거부·취소 필드를 보지
않았다. 체결되지 않은 주문은 거부·취소·당일 만료와 무관하게 `accepted`로 남았고, 다음 날에는 조회 결과가 비어서 역시
`accepted`였다. `has_open_order`는 최종 상태가 아닌 주문이 있으면 그 종목의 새 신호를 막으므로(`trading/repository.py`),
거부된 주문 하나로 그 종목 매매가 계속 멈췄고 폴링 대상도 쌓였다.

## 결정

- `BrokerAdapter.get_order_fill_status(broker_order_id, ordered_at=None)`: 파사드가 주문 기록 시각(`Order.created_at`, UTC)을
  넘기고, KIS 어댑터는 그 KST 날짜로 조회한다. 응답 행은 `odno`가 같은 행을 고른다.
- 상태 해석 (위에서부터):
  1. 전량 체결 → `filled`
  2. 거부 수량(`rjct_qty`) > 0이고 체결 없음 → `rejected`
  3. 취소 확인(`cncl_yn=Y` 또는 `cncl_cfrm_qty`/`rjct_qty` > 0) → `cancelled` (부분 체결분은 그대로 반영)
  4. 지난 거래일 주문의 남은 수량 → `cancelled` (국내 주식 주문은 당일만 유효)
  5. 그 밖에 체결 있음 → `partially_filled`, 없음 → `accepted`
- 지난 날짜로 조회했는데도 주문이 없으면 `unknown`으로 남긴다. 체결됐을 수도 있으므로 닫지 않는다.
- 체결 수량은 있는데 평균 단가(`avg_prvs`, 없으면 `tot_ccld_amt / tot_ccld_qty`)를 모르면 `accepted`로 두고 다음 폴링을 기다린다.
  단가 없이 최종 상태로 닫으면 포지션 반영이 영영 빠진다.
- `list_pending`(폴링 대상)에서 `unknown`을 뺀다. `has_open_order`에는 계속 포함돼 종목은 막는다 — 사람이 정리한다.

## 검토한 대안

| 대안 | 장점 | 단점 | 고르지 않은 이유 |
|---|---|---|---|
| 일정 시간이 지난 `accepted`를 자동으로 `cancelled` | 단순 | 실제로 체결된 주문을 놓치면 포지션 누락 → 한도를 넘는 재매수 | 돈이 걸린 상태를 시간만으로 추측함 |
| `broker_order_id`에 주문 날짜를 넣기 | 인터페이스 변경 없음 | 기존 주문번호 형식이 바뀌고 데이터 이전 필요 | `ordered_at` 선택 인자가 더 작은 변경 |
| 조회 결과가 비면 `cancelled` | 종목이 빨리 풀림 | 조회 오류·지연과 구분 불가 | 실패 시 매매하지 않는 쪽(`unknown`)을 택함 |

## 결과

- 거부·취소·지난 거래일 만료 주문이 최종 상태가 되어 그 종목의 새 신호가 다시 나간다.
- 응답 필드(`rjct_qty`, `cncl_yn`, `cncl_cfrm_qty`, `rmn_qty`, `tot_ccld_amt`)는 KIS 공식 문서 기준이며 실제 계좌로 검증하지 못했다.
  모의투자 계좌로 거부·취소 주문을 하나씩 만들어 확인해야 한다 (`docs/runbook.md` 2절).
- 당일 장 마감 뒤에도 그날의 미체결 주문은 다음 거래일 첫 폴링 전까지 `accepted`로 남아 그 종목을 막는다.
