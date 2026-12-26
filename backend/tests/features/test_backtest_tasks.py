"""백테스트가 주문 작업과 다른 큐를 쓰는지 확인한다. 같은 워커에서 돌면 주문과 손절이 그만큼 늦어진다."""

from pathlib import Path

import pytest

from app.celery_app import celery_app
from app.features.backtest.tasks import BACKTEST_QUEUE, run_backtest_task
from app.features.trading.tasks import poll_pending_order_fills, submit_order_task

ROOT = Path(__file__).resolve().parents[3]


def _queue_of(task) -> str:
    options = {"queue": task.queue} if getattr(task, "queue", None) else {}
    return celery_app.amqp.router.route(options, task.name, (), {})["queue"].name


def test_backtest_uses_its_own_queue():
    assert _queue_of(run_backtest_task) == BACKTEST_QUEUE
    assert _queue_of(submit_order_task) != BACKTEST_QUEUE
    assert _queue_of(poll_pending_order_fills) != BACKTEST_QUEUE
    assert "app.features.backtest.tasks" in celery_app.conf.include


@pytest.mark.parametrize("compose", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_compose_runs_one_backtest_at_a_time(compose):
    path = ROOT / compose
    if not path.exists():
        pytest.skip("backend 폴더만 있는 환경")
    text = path.read_text(encoding="utf-8")
    assert f"worker -Q {BACKTEST_QUEUE} --loglevel=info --concurrency=1" in text
