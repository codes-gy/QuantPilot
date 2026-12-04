# paper 모드 코인 주문이 시뮬레이션 체결 없이 매번 거부됐다

## 문제 (왜 중요했나)

문서는 paper 모드 코인 주문이 시뮬레이션 체결 경로를 쓴다고 했지만, 실제로는 그런 경로가 없었다. paper 모드에서 코인 전략을
켜면 주문이 Upbit 어댑터에서 `NotImplementedError`로 막혀 `rejected`로 끝나고, 매수 쿨다운(60초)이 끝날 때마다 같은 신호로
다시 거부될 주문이 생겼다. 실제 주문이 나가지는 않았지만, 실전 전에 코인 전략을 모의로 검증할 방법이 없었다.

## 분석

- 원인
  - `backend/app/features/broker/factory.py:24` (수정 전 `b719800`): paper 모드에서도 `UpbitBrokerAdapter(live=False)`를 돌려줌
  - `backend/app/features/broker/upbit/client.py:66-71`: `_require_live`가 주문 전에 `NotImplementedError`
  - `backend/app/features/risk/guard.py`: 문서가 말한 시뮬레이션 체결 메서드가 없음
  - `ARCHITECTURE.md:76`: "리스크 가드의 시뮬레이션 체결 경로를 사용하도록 강제한다"
- 재현: `TRADING_MODE=paper`에서 `get_broker_adapter(AssetClass.CRYPTO)`로 만든 브로커를 `OrderExecutionFacade`에 넣고
  `KRW-BTC` 0.001 매수를 제출한다.
- 대안 비교: [ADR 0005](../adr/0005-simulate-paper-crypto-fills-from-price-cache.md)
- 선택: 브로커 포트 뒤에 시뮬레이션 어댑터(`broker/upbit/paper.py`)를 두고 팩토리가 paper 모드에서 돌려준다. 체결가는 시세 캐시 최신가.

## 조치

- 커밋 `c08a125` (브랜치 `improve/phase2`, PR #13)
- `broker/upbit/paper.py`(새 파일), `broker/factory.py`, `broker/upbit/client.py`(문서 문구), `ARCHITECTURE.md`
- 테스트: `backend/tests/features/test_upbit_paper_broker.py` 8개

## 결과

| 지표 | 수정 전 | 수정 후 |
|---|---|---|
| paper 모드 `get_broker_adapter(CRYPTO)` | `UpbitBrokerAdapter` | `UpbitPaperBrokerAdapter` |
| paper 모드 `KRW-BTC` 0.001 매수 주문 상태 | `rejected` (`NotImplementedError`) | `filled` |
| 매수 후 `KRW-BTC` 포지션 | 없음 | 0.001 |
| `test_upbit_paper_broker.py` | 수집 오류(모듈 없음) | 8 passed |

측정 방법: 수정 전 커밋(`b719800`)과 수정 후 코드에 같은 입력을 넣는 스크립트(인메모리 저장소, 시세 1억 원 고정)의 출력.
Upbit 서버는 호출하지 않았다. 실제 시세 대비 시뮬레이션 체결가의 차이(슬리피지)는 미측정.
