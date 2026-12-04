"""live 모드 기동 안전장치가 API뿐 아니라 실제로 주문을 내는 프로세스에서도 동작하는지 검사.

docker-compose의 celery-worker / celery-beat / strategy-runner / ingestor는 app.main을
import하지 않는다. 각 프로세스의 진입점을 별도 파이썬 프로세스로 실행해, TRADING_MODE=live인데
자격증명이 비어 있으면 DB/Redis에 연결하기 전에 거부하고 종료하는지 확인한다.
(같은 프로세스에서 import하면 get_settings()의 lru_cache 때문에 환경변수가 반영되지 않는다.)
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
REFUSAL_MESSAGE = "실전 매매 모드 기동을 거부합니다"

ENTRYPOINTS = {
    # celery -A app.celery_app worker/beat 는 이 모듈을 import하면서 시작한다.
    "celery_app": ["-c", "import app.celery_app"],
    "strategy-runner": ["-m", "app.features.strategy.runner"],
    "ingestor": ["-m", "app.features.market_data.ingestor"],
}


def _live_env_without_credentials() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("KIS_LIVE_")}
    env.update(
        TRADING_MODE="live",
        SECRET_KEY="change-me",
        # 연결을 시도하면 바로 실패하도록 닫힌 포트를 지정 (거부 전에 연결을 시도하면 다른 오류가 난다)
        DATABASE_URL="postgresql+asyncpg://x:x@127.0.0.1:1/x",
        REDIS_URL="redis://127.0.0.1:1/0",
        CELERY_BROKER_URL="redis://127.0.0.1:1/1",
        CELERY_RESULT_BACKEND="redis://127.0.0.1:1/2",
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
    )
    return env


@pytest.mark.parametrize("name", list(ENTRYPOINTS))
def test_order_side_processes_refuse_to_start_in_unsafe_live_mode(name: str) -> None:
    proc = subprocess.run(
        [sys.executable, *ENTRYPOINTS[name]],
        cwd=BACKEND_DIR,
        env=_live_env_without_credentials(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )

    assert proc.returncode != 0, f"{name} started in unsafe live mode"
    assert REFUSAL_MESSAGE in proc.stderr, proc.stderr[-2000:]
