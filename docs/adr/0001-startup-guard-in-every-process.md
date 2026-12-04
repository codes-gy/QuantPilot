# 0001. live 모드 기동 검사를 주문 경로의 모든 프로세스 진입점에서 실행한다

- 상태: 제안됨 (PR 리뷰 대기)
- 날짜: 2026-12-04

## 맥락

`Settings.assert_safe_to_start()`는 `TRADING_MODE=live`인데 `SECRET_KEY`가 기본값이거나 `KIS_LIVE_*`가 비어 있으면
기동을 거부한다. 그런데 이 함수는 `backend/app/main.py:16`(api)에서만 호출됐다. 실제로 주문을 내는
celery-worker, 신호를 만드는 strategy-runner, celery-beat, ingestor는 `app.main`을 import하지 않아 검사 없이 떴다.
운영 compose는 `restart: unless-stopped`라 api만 재시작을 반복하고 나머지는 그대로 돌 수 있었다.

## 결정

- `app/celery_app.py` 모듈 로드 시점에 검사한다. celery-worker/celery-beat(`celery -A app.celery_app`)와
  `trading.tasks`를 import하는 strategy-runner가 모두 이 모듈을 거친다.
- strategy-runner의 `run()`, ingestor의 `main()` 시작 시에도 명시적으로 한 번 더 호출한다
  (import 구조가 바뀌어도 검사가 빠지지 않게).
- 각 진입점을 별도 파이썬 프로세스로 띄워 거부되는지 확인하는 테스트를 둔다
  (`backend/tests/core/test_process_startup_guard.py`).

## 검토한 대안

| 대안 | 장점 | 단점 | 고르지 않은 이유 |
|---|---|---|---|
| `Settings`에 pydantic 검증기로 넣기 (생성 시 바로 실패) | 설정을 쓰는 모든 코드가 자동으로 검사됨 | 마이그레이션·계정 생성 스크립트 등 주문과 무관한 도구도 같이 막힘. 기존 테스트가 `Settings(...)`를 만든 뒤 검사하는 구조라 고칠 범위가 큼 | 변경 범위가 커지고 동작이 암묵적이 됨 |
| docker-compose에 기동 전 검사 명령 추가 (`sh -c "python -c ... && celery ..."`) | 코드 변경 없음 | compose 파일 두 개에 중복, 다른 실행 방식(직접 실행, 다른 배포)에서는 빠짐 | 검사가 실행 환경에 의존함 |
| 진입점마다 호출 (채택) | 명시적이고 범위가 작음, 프로세스 단위 테스트 가능 | 새 프로세스를 추가할 때 호출을 잊을 수 있음 | — |

## 결과

- live 설정이 잘못되면 다섯 프로세스 모두 시작 단계에서 종료한다. 운영 구성에서는 재시작을 반복하므로
  `docker compose ps`/로그로 바로 드러난다 (`docs/runbook.md` 3절).
- 새 상시 프로세스를 추가할 때는 진입점에서 `get_settings().assert_safe_to_start()`를 호출하고
  `test_process_startup_guard.py`의 `ENTRYPOINTS`에 추가해야 한다.
