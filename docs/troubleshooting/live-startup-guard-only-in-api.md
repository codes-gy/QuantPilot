# live 모드 기동 검사가 API 프로세스에서만 돌았다

## 문제 (왜 중요했나)

`TRADING_MODE=live`인데 `SECRET_KEY`가 기본값이거나 KIS 실전 자격증명이 비어 있으면 "기동 자체를 거부"한다고
README에 적혀 있었다. 실제로 거부하는 건 api 하나였고, 주문을 내는 celery-worker와 신호를 만드는
strategy-runner, celery-beat, ingestor는 그대로 떴다. 운영 compose(`restart: unless-stopped`)에서는 api만 재시작을
반복하고 나머지는 계속 돌 수 있었다.

## 분석

- 원인: `Settings.assert_safe_to_start()` 호출이 `backend/app/main.py:16` 한 곳뿐이었다. 나머지 프로세스의 진입점
  (`docker-compose.yml:59,67,75,83`, `docker-compose.prod.yml:112-143`)은 `app.main`을 import하지 않는다.
- 재현: 자격증명 없이 `TRADING_MODE=live`로 각 진입점을 실행한다. 수정 전에는 검사 없이 DB/Redis 연결 단계까지
  진행했다 (테스트에서는 닫힌 포트를 줘서 `ConnectionRefusedError`로 끝남).
  ```bash
  TRADING_MODE=live SECRET_KEY=change-me DATABASE_URL=... python -m app.features.strategy.runner
  ```
- 대안 비교: pydantic 검증기, compose 기동 명령, 진입점별 호출 — [ADR 0001](../adr/0001-startup-guard-in-every-process.md)
- 선택: 진입점별 호출. `app/celery_app.py` 모듈 로드 시(worker, beat, runner가 거침) + runner `run()` + ingestor `main()`.

## 조치

- 커밋 `a4b4968` (브랜치 `improve/high-findings-docs`)
- `backend/app/celery_app.py`, `backend/app/features/strategy/runner.py`, `backend/app/features/market_data/ingestor.py`
- 테스트 `backend/tests/core/test_process_startup_guard.py`: 세 진입점을 별도 프로세스로 실행해 종료 코드와 거부 메시지 확인

## 결과

| 지표 | 수정 전 | 수정 후 |
|---|---|---|
| live + 빈 자격증명으로 실행한 진입점 중 기동 거부한 수 (celery_app, strategy-runner, ingestor) | 0/3 (3개 모두 연결 단계까지 진행, `ConnectionRefusedError`) | 3/3 (`실전 매매 모드 기동을 거부합니다`로 종료) |
| `test_process_startup_guard.py` | 3 failed | 3 passed |

측정 방법: Windows, Python 3.12.7에서 `pytest tests/core/test_process_startup_guard.py`를 수정 전 코드와 수정 후 코드에
각각 실행한 출력. Docker 컨테이너로 실제 운영 compose를 띄워 확인하지는 않았다 (미측정).
