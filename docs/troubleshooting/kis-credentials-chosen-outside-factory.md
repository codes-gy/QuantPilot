# KIS 자격증명을 factory 밖에서 고르고, paper 모드에서도 실전 토큰을 발급했다

## 문제 (왜 중요했나)

`broker/factory.py`는 "TRADING_MODE 분기는 이 팩토리에서만 한다"고 적혀 있었지만, KIS 어댑터와 토큰 갱신 task가 각자
live/paper 자격증명을 골랐다. 분기 지점이 여러 곳이면 한 곳만 고쳐도 실수로 실전 자격증명이 쓰일 수 있다. 실제로 토큰 갱신
task는 paper 모드에서도 live 키가 있으면 6시간마다 실전 토큰을 발급했다.

## 분석

- 원인 (수정 전 `b719800`)
  - `backend/app/features/broker/kis/client.py:40-50`: 생성자에서 `settings.kis_live_* if live else settings.kis_paper_*`
  - `backend/app/features/broker/kis/tasks.py:15`: `for mode_key, live in (("paper", False), ("live", True))` — 모드와 무관하게 둘 다 갱신
- 재현: paper 모드, paper·live 앱키를 모두 넣고 `refresh_kis_token()` 실행 (`KISAuth.refresh_token`은 가짜로 바꿔 실제 호출 없음).
- 선택: `factory.kis_credentials(live)` 한 곳에서만 고르고, 어댑터는 생성자로만 받는다. 토큰 갱신은 현재 모드만.

## 조치

- 커밋 `757bcce` (브랜치 `improve/phase2`, PR #13)
- `broker/factory.py`(`kis_credentials`, `is_live_mode`), `broker/kis/client.py`, `broker/kis/tasks.py`
- 테스트: `tests/features/test_kis_credentials_selection.py` 5개

## 결과

| 지표 | 수정 전 | 수정 후 |
|---|---|---|
| paper 모드 `refresh_kis_token()`이 갱신한 토큰 | `paper`, `live` | `paper` |
| `KISBrokerAdapter.__init__`이 `kis_live_*`/`kis_paper_*` 설정을 직접 읽음 | 예 | 아니오 |
| `test_kis_credentials_selection.py` | 3 failed, 2 passed | 5 passed |

측정 방법: 같은 설정으로 수정 전 커밋(`b719800`)과 수정 후 task를 실행한 스크립트 출력. KIS 서버는 호출하지 않았다.
