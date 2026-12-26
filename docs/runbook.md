# 운영 런북: 실전(live) 모드 전환 전 체크리스트

`TRADING_MODE`를 `paper`에서 `live`로 바꾸기 **전에** 아래 항목을 위에서부터 순서대로 확인합니다.
하나라도 확인하지 못했으면 전환하지 않습니다. 명령 예시는 서버 운영 구성(`docker-compose.prod.yml`) 기준이고,
개발 PC에서는 `-f docker-compose.prod.yml`을 빼고 실행합니다.

```bash
C="docker compose -f docker-compose.prod.yml"
PSQL="$C exec postgres psql -U quantpilot -d quantpilot"
```

## 1. 코드와 DB 버전

- [ ] 서버 이미지가 포지션 모드 분리(Alembic `c3f1a9d2e7b4`) 이후 버전인가요?
  ```bash
  $C run --rm migrate alembic current     # a4d8f0b6c2e5 (head) 가 나와야 함
  ```
- [ ] 마이그레이션이 아래 메시지로 실패했다면, 기존 포지션이 모의/실전 중 어느 쪽인지 사람이 정해야 합니다.
  ```
  RuntimeError: positions has N row(s) and orders has M live order(s): cannot tell whether existing positions are paper or live ...
  ```
  1. 기존 포지션을 봅니다: `$PSQL -c "SELECT symbol, quantity, avg_entry_price FROM positions;"`
  2. KIS 실전 계좌(HTS/MTS)의 보유 종목과 비교합니다.
  3. 전부 모의라면 `paper`, 전부 실전이라면 `live`로 지정해 다시 실행합니다.
     ```bash
     $C run --rm migrate alembic -x existing_positions_mode=paper upgrade head
     ```
  4. 섞여 있다면 한쪽으로 지정해 올린 뒤, 다른 쪽 행을 SQL로 고칩니다
     (`UPDATE positions SET trading_mode = 'live' WHERE symbol = '...';`).
  5. 마이그레이션이 끝나야 `migrate` 다음 서비스들이 뜹니다. `bash deploy/deploy.sh`로 다시 올립니다.

## 2. 모의투자에서 먼저 확인할 것

- [ ] paper 모드에서 KIS 모의투자 키로 최소 한 번 **매수 → 체결 확인 → 매도**가 끝까지 돌았나요?
  - `get_order_fill_status`(체결 조회 TR `VTTC8001R`/`TTTC8001R`)는 공식 문서 기준으로만 작성됐고 실제 계좌로
    검증되지 않았습니다 (`backend/app/features/broker/kis/client.py`). 이 단계를 건너뛰지 않습니다.
  - 확인 방법: 주문 후 `$PSQL -c "SELECT client_order_id, side, quantity, status, filled_quantity FROM orders WHERE trading_mode='paper' ORDER BY created_at DESC LIMIT 5;"`
    에서 `accepted` → `filled`로 바뀌고, `GET /api/v1/positions`에 수량이 반영되는지 봅니다.
- [ ] KIS 모의투자에서 **거부되는 주문**(예: 잔고보다 큰 매수)과 **취소된 주문**, **장 마감까지 체결되지 않은 지정가 주문**을
  하나씩 만들어, 각각 `rejected`/`cancelled`로 닫히는지 확인했나요? 체결 조회의 거부·취소 필드(`rjct_qty`, `cncl_yn`,
  `cncl_cfrm_qty`)도 공식 문서 기준으로만 작성됐습니다 ([ADR 0013](./adr/0013-close-kis-orders-by-order-date.md)).
  지난 거래일 주문은 다음 거래일 첫 폴링(10초 주기)에 닫힙니다.
- [ ] 모의투자에서 **잔고 대조**가 도는지 확인했나요? 체결이 끝난 뒤 평일 08시부터 18시 사이에 10분 넘게 두고,
  워커 로그에 `balance reconciliation failed`나 `balance_mismatch`가 없어야 합니다. 잔고 응답 필드와 여러 쪽 조회도 공식 문서
  기준으로만 작성됐습니다 ([ADR 0020](./adr/0020-block-buys-when-broker-balance-differs.md)).
- [ ] paper 모드 로그에 `outcome UNKNOWN at broker` 오류가 있었다면 원인을 먼저 확인했나요?
  ```bash
  $C logs --since 24h celery-worker | grep -i "unknown"
  ```

## 3. `.env` 설정

- [ ] `SECRET_KEY`를 기본값(`change-me`)이 아닌 값으로 바꿨나요?
- [ ] `KIS_LIVE_APP_KEY`, `KIS_LIVE_APP_SECRET`, `KIS_LIVE_ACCOUNT_NO`(`12345678-01` 형식),
      `KIS_LIVE_BASE_URL`, `KIS_LIVE_WS_URL` 다섯 개를 모두 채웠나요?
  - 하나라도 비어 있으면 api, celery-worker, celery-beat, strategy-runner, ingestor가 모두
    `실전 매매 모드 기동을 거부합니다`를 남기고 종료합니다. 운영 구성은 `restart: unless-stopped`라 재시작을
    반복하므로, 전환 직후 아래로 확인합니다.
    ```bash
    $C ps                                            # Restarting 상태인 서비스가 없어야 함
    $C logs --since 5m | grep "기동을 거부"            # 아무 것도 나오지 않아야 함
    ```
- [ ] `DAILY_LOSS_LIMIT_KRW`에 값을 넣었나요? 비워 두면 일일 손실 한도가 꺼진 상태입니다.
  일일 실현손익은 모드별로 따로 쌓이므로(`daily_pnl:live:<날짜>`), live로 바꾼 날은 0원부터 다시 셉니다.
- [ ] `UPBIT_ACCESS_KEY`/`UPBIT_SECRET_KEY`: live 모드에서는 코인 전략이 실제 Upbit 주문을 냅니다.
  paper 모드의 코인 주문은 Upbit 주문 API를 호출하지 않고 시세 캐시 최신가로 체결을 흉내 냈을 뿐이라(슬리피지 0, 수수료 0.05% 가정,
  [ADR 0010](./adr/0010-simulate-paper-crypto-fills-from-price-cache.md)) 실제 Upbit 주문 경로는 검증되지 않았습니다.
  코인을 실전으로 돌릴 생각이 없다면 코인 전략을 모두 일시정지합니다.

## 4. 남아 있는 미확인 주문 정리

브로커 주문번호 없이 남은 `pending`과 `unknown` 주문은 실제로 접수됐을 수 있어서, 시간이 지나도 같은 종목의
신규 주문을 계속 막습니다. 자동으로 풀리지 않습니다.

- [ ] live 쪽에 정리 안 된 주문이 없나요?
  ```bash
  $PSQL -c "SELECT client_order_id, symbol, side, quantity, status, created_at FROM orders
            WHERE trading_mode='live' AND status IN ('pending','unknown') AND broker_order_id IS NULL;"
  ```
- 정리 방법 (주문마다):
  1. KIS HTS/MTS 주문체결 내역에서 그 시각·종목·수량의 주문이 있는지 확인합니다. 코인은 Upbit 앱의 거래내역에서 봅니다.
     Upbit 주문번호(uuid)는 앱에 보이지 않으므로, 접수된 코인 주문은 체결 결과를 보고 아래 `unknown` 정리 방법으로 닫습니다.
  2. **접수되지 않았다면** 거부로 닫습니다.
     ```sql
     UPDATE orders SET status = 'rejected' WHERE client_order_id = '<id>';
     ```
  3. **접수됐다면** KIS 주문번호를 `조직번호:주문번호` 형식으로 넣고 `accepted`로 바꿉니다. 체결 폴링(10초 주기)이
     체결 수량을 가져와 포지션에 반영합니다.
     ```sql
     UPDATE orders SET status = 'accepted', broker_order_id = '<KRX_FWDG_ORD_ORGNO>:<ODNO>' WHERE client_order_id = '<id>';
     ```
- 체결 조회에서 주문을 찾지 못해 `unknown`이 된 주문(브로커 주문번호 **있음**)도 같은 방법으로 정리합니다.
  이 주문은 매 주기 다시 조회하지 않습니다.
  ```bash
  $PSQL -c "SELECT client_order_id, symbol, side, quantity, broker_order_id, created_at FROM orders
            WHERE trading_mode='live' AND status='unknown' AND broker_order_id IS NOT NULL;"
  ```
  KIS 주문 내역에서 체결 수량을 확인해, 체결이 없으면 `cancelled`로, 체결이 있으면 `filled_quantity`·`avg_fill_price`를 넣고
  `filled`/`cancelled`로 닫은 뒤 `positions`의 수량·평단을 같이 맞춥니다 (이 경로는 포지션을 자동으로 고치지 않습니다).
- 워커 로그에 `broker reported cumulative fill ... below the recorded`와 함께 `unknown`이 된 주문은, 끝났다는 응답의 체결 수량이
  이미 반영한 수량보다 적었던 주문입니다. 증권사 체결 내역이 `filled_quantity`와 같으면 상태만 닫고, 다르면 그 차이만큼
  `positions`도 고칩니다. 그 종목은 정리할 때까지 손절을 포함해 새 주문이 나가지 않습니다.
- 워커 컨테이너가 메모리 상한으로 재시작되면 주문 도중이던 건이 `pending`으로 남을 수 있습니다
  (`deploy/README.md` 메모리 구성 참고). 전환 후에도 위 쿼리를 주기적으로 확인합니다.
- 즉시 체결 응답(paper 코인 등)을 받은 뒤 DB 기록이 실패하면 주문과 포지션 변경이 함께 롤백되고 주문은 `pending`(주문번호 없음)으로
  남습니다 ([ADR 0015](./adr/0015-settle-fills-in-one-transaction.md)). 워커 로그의
  `but recording it failed`(앞에 `was filled at broker (조직번호:주문번호)`)에 브로커 주문번호가 있으니, 위 3번처럼 정리하되 이미 체결된 주문이므로
  `filled_quantity`·`avg_fill_price`를 넣고 `positions`도 함께 맞춥니다.

## 4-1. 증권사 잔고와 수량이 다르다는 알림이 왔을 때

5분마다 하는 대조에서 같은 차이가 두 번 이어지면 그 종목의 신규 매수를 멈춥니다. 매도와 손절은 계속 나갑니다.

1. 막힌 종목과 수량을 봅니다.
   ```bash
   $PSQL -c "SELECT trading_mode, symbol, app_quantity, broker_quantity, confirmed_at FROM position_mismatches
             WHERE confirmed_at IS NOT NULL AND resolved_at IS NULL;"
   ```
2. 그 종목의 앱 주문(`orders`)과 증권사 체결 내역을 비교해 원인을 찾습니다. 빠지거나 두 번 반영된 체결, 증권사 앱에서 직접 한 매매가
   흔한 경우입니다.
3. 앱 기록이 틀렸다면 그 종목의 미체결 주문이 없는 때에 `positions`의 `quantity`와 `avg_entry_price`를 함께 고칩니다.
   ```sql
   UPDATE positions SET quantity = <수량>, avg_entry_price = <평단가> WHERE trading_mode = '<모드>' AND symbol = '<종목>';
   ```
   포지션 행이 없으면(첫 매수의 체결이 빠진 경우) 새로 넣습니다. 직접 산 수량을 여기에 더하면 앱이 그 수량까지 손절로 팝니다.
4. 다음 대조에서 수량이 맞으면 저절로 풀리고 알림이 옵니다. `position_mismatches`를 손으로 고치지 않습니다. 차이가 남아 있으면 다시 막힙니다.

- 같은 계좌에서 그 종목을 직접도 들고 있다면 수량이 계속 달라 앱은 그 종목을 더 사지 않습니다.
- 워커 로그의 `balance reconciliation failed`는 조회 실패입니다. 막거나 풀지 않고 다음 주기에 다시 확인합니다. 계속 나오면 대조가
  멈춘 상태이니 앱 키와 증권사 점검 시간을 확인합니다.

## 5. 전략과 포지션

- [ ] 전환 전에 모든 전략을 일시정지했나요? 전환 후 하나씩 켭니다.
- [ ] 한 종목에는 전략을 하나만 켤 수 있습니다 (두 번째는 409). 포지션은 종목 단위라, 전략을 바꿔 켜면 새 전략이 기존 포지션을
  이어받아 자기 손절·청산 기준으로 관리합니다. 러너 로그에 `active strategies ... not trading it`가 보이면 같은 종목 전략이
  둘 켜진 것이니 하나를 끕니다 ([ADR 0011](./adr/0011-one-active-strategy-per-symbol.md)).
- [ ] 각 전략의 `max_position_size`(주 수)와 `stop_loss_pct`를 실전 금액 기준으로 다시 봤나요?
  - 러너는 진입 시 `max_position_size` 전량을 한 번에 시장가로 매수합니다.
  - 주문 직전 워커가 `보유 수량 + 미체결 매수 + 이번 수량 <= max_position_size`를 다시 확인하고,
    전략이 없거나 활성 상태가 아니면 매수를 거부합니다.
- [ ] 실전 계좌에 이미 들고 있는 종목이 있나요? 앱은 증권사 잔고를 `positions`에 가져오지 않습니다 (수량 비교만 합니다).
  live 모드의 `positions`는 비어서 시작하므로, 이미 보유한 종목은 앱이 손절하지 않고 매도도 거부합니다
  (보유 수량보다 많은 매도 거부). 감시 종목과 겹치지 않게 하거나, 그 종목은 앱 밖에서 관리합니다.
- [ ] 모의 포지션은 live로 바꿔도 그대로 paper로 남고 live 판단에 쓰이지 않습니다. 따로 지울 필요는 없습니다.

## 6. 한 곳에서만 실행

- [ ] PC와 서버에서 동시에 돌리고 있지 않나요? 같은 키로 전략이 두 곳에서 돌면 주문이 두 번 나갑니다
  (`deploy/README.md` 참고). 서버로 옮겼다면 PC는 `docker compose down`으로 내려 둡니다.

## 7. 전환과 전환 직후 확인

1. `.env`에서 `TRADING_MODE=live`로 바꿉니다.
2. `bash deploy/deploy.sh`로 다시 띄웁니다.
3. 확인합니다.
   - [ ] `curl -s localhost:8000/health` → `"trading_mode":"live"`
   - [ ] `$C ps`에서 모든 서비스가 Up (Restarting 없음)
   - [ ] `$C logs -f --tail=100 strategy-runner celery-worker`에 오류가 없음
4. 첫 전략을 켠 뒤 첫 주문이 `accepted` → `filled`로 바뀌는지, KIS 앱의 체결 내역과 수량·가격이 같은지 직접 비교합니다.

## 7-1. 로그와 지표 보기

- 운영 `.env`에 `LOG_FORMAT=json`을 넣으면 모든 프로세스가 한 줄 JSON 로그를 남깁니다. 주문 하나의 흐름:
  ```bash
  $C logs --since 24h celery-worker | grep '"client_order_id": "<id>"'
  $C logs --since 24h celery-worker | grep '"event": "order_submitted"' | grep -v '"status": "accepted"'   # 거부·불명·즉시 체결
  ```
- 주문 지표(로그인 토큰 필요, Prometheus 텍스트):
  ```bash
  curl -s -H "Authorization: Bearer $TOKEN" http://localhost:8000/api/v1/metrics
  # orders_total{mode="live",outcome="unknown",side="buy"} 가 늘었다면 4절대로 정리
  # 평균 브로커 응답 시간 = order_broker_seconds_sum / order_broker_seconds_count
  ```
  지표는 Redis 해시 `metrics:counters`에 쌓여 Redis 데이터가 지워지면 0부터 다시 셉니다.

## 8. 모의투자 1주 연속 운영 (사람이 할 일)

실전 전환 전에 paper 모드로 **5거래일 연속** 돌려 봅니다. 이 절은 절차만 적은 것이고, 아직 수행 기록은 없습니다.
결과는 아래 "기록할 것"을 표로 남겨 PR이나 이 문서 아래에 붙입니다.

준비 (월요일 장 시작 전)
1. `.env`: `TRADING_MODE=paper`, KIS 모의투자 키(`KIS_PAPER_*`), `DAILY_LOSS_LIMIT_KRW`를 실전에 쓸 값과 같게 넣습니다.
2. `bash deploy/deploy.sh` → `curl -s localhost:8000/health`가 `"trading_mode":"paper"`인지 확인합니다.
3. 실전에 쓸 전략과 **같은 설정**으로 전략을 켭니다 (주식 1~2개, 코인을 쓸 거라면 1개). 한 종목에 하나씩.
4. 앱으로 로그인해 하단 알림줄에 주문 알림이 뜨는지 확인할 수 있게 켜 둡니다.

매일 (장 마감 뒤, 15:40 이후)
- [ ] 모든 서비스가 Up인가요? `$C ps` (Restarting 없음), 재시작 횟수가 늘었다면 `$C logs --since 24h <서비스>`로 원인 확인
- [ ] 오늘 주문이 전부 최종 상태로 끝났나요?
  ```bash
  $PSQL -c "SELECT status, count(*) FROM orders WHERE trading_mode='paper' AND created_at::date = current_date GROUP BY status;"
  ```
  `pending`/`unknown`이 있으면 4절 방법으로 원인을 적고 정리합니다. `accepted`는 다음 거래일 첫 폴링에 닫혀야 합니다(전날 것 확인).
- [ ] 앱 포지션과 KIS 모의투자 계좌 잔고(HTS/MTS)의 종목, 수량이 같은가요? 자동 대조(4-1절)의 결과도 함께 봅니다. 다르면 날짜, 종목, 차이를 기록합니다.
- [ ] 로그에 아래가 있었나요? 있으면 건수와 시각을 기록합니다.
  ```bash
  $C logs --since 24h celery-worker celery-beat strategy-runner | grep -E "UNKNOWN|unexpected error while polling|not found in .* inquiry|active strategies|previous fill poll still running"
  ```
- [ ] 받은 앱 알림 수와 `orders` 행 수가 대략 맞나요? (API 재시작 중 알림은 유실될 수 있음)

주말 정리 (금요일 장 마감 뒤)
- 기록할 것: 거래일 수, 전략별 주문 수(체결/거부/취소/unknown), 포지션 불일치 건수, 서비스 재시작 횟수, 위 로그 건수,
  실현손익 합계(`daily_pnl:paper:*`), 사람이 손으로 정리한 주문 수
- 통과 기준(제안): 5거래일 동안 포지션 불일치 0건, 정리하지 못한 `pending`/`unknown` 0건, 원인을 모르는 재시작 0건.
  하나라도 못 지키면 원인을 고친 뒤 다시 5거래일을 돌립니다.

## 되돌리기

- `.env`에서 `TRADING_MODE=paper`로 바꾸고 `bash deploy/deploy.sh`를 실행합니다.
- live 주문·포지션은 DB에 live로 남아 있고, paper 모드에서는 읽히지 않습니다. 실전 계좌에 남은 보유 종목은
  앱이 더 이상 관리하지 않으므로 KIS 앱에서 직접 확인합니다.
- 마이그레이션 `c3f1a9d2e7b4`를 되돌리면(`alembic downgrade 85ea531eb367`) 같은 종목이 두 모드에 다 있을 때 거부됩니다.
  되돌리기 전 이미지로 배포를 되돌리는 경우의 주의는 `deploy/README.md` 5절을 참고합니다.
