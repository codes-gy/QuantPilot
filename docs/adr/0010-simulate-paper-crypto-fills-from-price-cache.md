# 0010. paper 모드 코인 주문은 시세 캐시 최신가로 즉시 체결된 것처럼 처리한다

- 상태: 제안됨 (PR 리뷰 대기)
- 날짜: 2026-12-05

## 맥락

Upbit에는 모의투자 서버가 없다. 문서(ARCHITECTURE.md 5절)는 paper 모드에서 "리스크 가드의 시뮬레이션 체결 경로"를
쓴다고 했지만 `RiskGuard`(`backend/app/features/risk/guard.py`)에는 그런 경로가 없었다. 팩토리는 paper 모드에서도
`UpbitBrokerAdapter(live=False)`를 돌려줬고, 이 어댑터는 주문 API 호출 전에 `NotImplementedError`를 던졌다.
1차 수정(`e7f2beb`) 이후 이 주문은 `rejected`로 닫히지만, 코인 전략은 매수 쿨다운(60초)이 끝날 때마다 같은 신호로
거부될 주문을 다시 만들었다. paper 모드에서 코인 전략을 끝까지(매수 → 포지션 → 손절/청산) 돌려 볼 방법이 없었다.

## 결정

- `broker/upbit/paper.py`에 `UpbitPaperBrokerAdapter`를 두고, `broker/factory.py`가 paper 모드 `CRYPTO`에서 이 어댑터를,
  live 모드에서만 실제 `UpbitBrokerAdapter`를 돌려준다.
- 체결가는 ingestor가 Upbit 공개 WebSocket으로 채우는 시세 캐시(`PriceCachePort.get_latest_price`)의 최신가다.
  수수료 0.05%를 가정해 실제 어댑터와 같은 "수수료 반영 실효 단가"로 돌려준다.
- 최신가가 없으면(캐시 TTL 30초 경과) 추측하지 않고 `BrokerAPIError`로 거부한다. 최소 주문 금액(5,000원), 원화 마켓 제한은
  실제 어댑터와 같게 적용한다. 바로 체결되지 않는 지정가 주문은 지원하지 않고 거부한다.
- 결과는 실제 주문과 같은 `OrderExecutionFacade` 경로로 주문 기록·포지션·일일 손익에 반영된다.
- 실제 어댑터의 `_require_live` 방어는 그대로 둔다 (이중 방어).

## 검토한 대안

| 대안 | 장점 | 단점 | 고르지 않은 이유 |
|---|---|---|---|
| 문서대로 `RiskGuard`에 시뮬레이션 체결을 넣기 | 문서와 일치 | 리스크 검사와 체결 흉내가 한 클래스에 섞이고, 파사드가 브로커 대신 가드를 불러야 함 | 브로커 포트 뒤에 두면 파사드·저장소 코드를 바꾸지 않아도 됨 |
| 문서만 고치고 paper 코인은 계속 거부 | 코드 변경 없음 | paper 모드로 코인 전략을 검증할 수 없음, 쿨다운마다 거부 주문이 쌓임 | 기능 공백이 그대로 남음 |
| 시세 캐시 대신 Upbit 공개 ticker REST 호출 | 캐시가 비어도 체결 가능 | 주문마다 외부 호출, 러너가 본 가격과 다른 가격일 수 있음 | 러너가 판단한 시세와 같은 소스를 쓰는 편이 일관됨 |
| 시뮬레이션 어댑터 + 시세 캐시 (채택) | 파사드·저장소 그대로, 외부 주문 호출 없음 | 슬리피지·호가 깊이 미반영, 미체결 지정가 미지원 | — |

## 결과

- paper 모드 코인 주문이 `filled`로 끝나고 포지션·실현손익이 쌓인다. 일일 손익 Redis 키는 `daily_pnl:paper:*`라 live와 섞이지 않는다.
- 시뮬레이션 체결은 실제보다 낙관적이다(슬리피지 0). paper 성과를 live 기대 성과로 읽으면 안 된다.
- `broker_order_id`는 `paper-<uuid>` 형태라 실제 Upbit 주문번호와 구분된다.
