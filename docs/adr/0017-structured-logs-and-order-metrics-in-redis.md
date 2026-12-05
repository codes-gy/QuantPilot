# 0017. 구조화 로그는 JSON 한 줄, 주문 지표는 Redis 해시에 쌓아 API가 Prometheus 텍스트로 보여준다

- 상태: 제안됨 (PR 리뷰 대기)
- 날짜: 2026-12-05

## 맥락

로그는 `%(asctime)s %(levelname)s %(name)s %(message)s` 텍스트뿐이라, 특정 주문(`client_order_id`)의 흐름을 찾으려면 문장을
grep해야 했다. 주문이 몇 건 나가고 거부·불명이 몇 건인지, 브로커 응답이 얼마나 걸리는지 볼 지표도 없었다.
주문은 Celery 워커에서, 조회는 API 프로세스에서 일어나므로 프로세스 메모리 카운터로는 합칠 수 없다.

## 결정

- `LOG_FORMAT=json`이면 `JsonFormatter`로 한 줄 JSON(timestamp, level, logger, message + `extra` 필드). 기본은 기존 텍스트.
  API·러너·ingestor는 `configure_logging()`, Celery 워커는 `setup_logging` 신호로 같은 설정을 쓴다.
- 파사드가 `event=order_submitted`(결과, `broker_ms`, 사유)와 `event=order_fill_recorded`(체결 수량·단가·실현손익)를 남긴다.
- 주문 지표는 Redis 해시 `metrics:counters`에 `HINCRBYFLOAT`로 쌓는다: `orders_total{mode,side,outcome}`,
  `order_fills_total{mode,side}`, `order_broker_seconds_sum/count{mode}`. 기록은 0.5초 제한, 실패해도 예외를 올리지 않는다.
- 시세 릴레이처럼 API 프로세스 안의 고빈도 이벤트는 메모리 카운터(`price_ticks_received_total`, `price_ticks_sent_total`).
- `GET /api/v1/metrics`(로그인 필요)가 둘을 Prometheus 텍스트 형식으로 합쳐 보여준다.

## 검토한 대안

| 대안 | 장점 | 단점 | 고르지 않은 이유 |
|---|---|---|---|
| prometheus_client 멀티프로세스 모드 | 표준 라이브러리, 히스토그램 | 공유 디렉터리·컨테이너 간 볼륨 필요, 의존성 추가 | 워커·API가 다른 컨테이너라 파일 공유가 번거로움 |
| StatsD/OpenTelemetry 수집기 | 확장성 | 1GB 서버에 수집기 컨테이너 추가 | 운영 자원 부담 |
| DB 주문 테이블을 집계 | 추가 저장소 없음 | 지연 시간은 기록 안 됨, 조회마다 집계 | 지연 지표가 필요 |
| 인증 없는 `/metrics` | Prometheus 스크레이프 설정이 간단 | 주문 수가 외부에 노출 | 다른 API와 같게 로그인 요구 |

## 결과

- `LOG_FORMAT=json` 실행 예: `{"timestamp": "...", "level": "INFO", "logger": "app.features.trading.facade", "message": "order cid-1 submitted: filled", "event": "order_submitted", "client_order_id": "cid-1", ...}`
- 실제 Redis 테스트에서 다른 인스턴스(워커 흉내)가 쌓은 카운터를 API 쪽 인스턴스가 읽는다.
- 히스토그램 버킷은 없다 (평균 지연 = sum / count). Redis 데이터가 지워지면 카운터도 0부터 다시 쌓인다.
