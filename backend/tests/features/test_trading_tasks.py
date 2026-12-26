"""submit_order_task 설정 테스트."""

import os
from datetime import UTC, datetime, timedelta

import pytest
from kombu import Connection

from app.celery_app import celery_app
from app.features.strategy.submit_guard import SELL_COOLDOWN_SECONDS
from app.features.trading.reconciliation import CONFIRM_AFTER
from app.features.trading.tasks import submit_order_task


def test_submit_order_task_does_not_auto_retry_broker_errors():
    """브로커 오류 뒤 같은 주문을 자동 재전송하지 않는다. 접수 여부를 모르는 상태에서
    재전송하면 중복 주문이 될 수 있다 — 다음 신호(새 client_order_id)가 다시 판단한다."""
    assert not getattr(submit_order_task, "autoretry_for", ())


# --- 큐에 밀린 주문의 만료 ---


def test_queued_order_expires_and_outlives_the_sell_cooldown():
    """만료가 매도 쿨다운보다 길어야, 러너가 다시 낸 손절 매도와 앞선 매도의 유효 시간이 이어진다."""
    assert submit_order_task.expires is not None
    assert SELL_COOLDOWN_SECONDS < submit_order_task.expires <= 60


@pytest.mark.skipif(not os.environ.get("QUANTPILOT_TEST_REDIS_URL"), reason="needs QUANTPILOT_TEST_REDIS_URL")
def test_delay_puts_the_expiry_into_the_queued_message():
    """러너가 쓰는 delay()가 실제로 큐에 넣은 메시지에 만료 시각이 들어 있어야 한다."""
    with Connection(os.environ["QUANTPILOT_TEST_REDIS_URL"]) as connection:
        with connection.SimpleQueue("order-expiry-check") as queue:
            before = datetime.now(UTC)
            submit_order_task.apply_async(
                kwargs=dict(client_order_id="cid", symbol="005930", side="sell", quantity=1),
                connection=connection, routing_key="order-expiry-check", exchange="order-expiry-check",
                ignore_result=True,
            )
            message = queue.get(timeout=5)
            message.ack()
    expires = datetime.fromisoformat(message.headers["expires"])
    assert timedelta(0) < expires - before <= timedelta(seconds=submit_order_task.expires + 1)


def test_balance_reconciliation_is_scheduled_on_the_existing_worker_queue():
    """운영 서버 메모리가 1GB라 새 프로세스 없이 주문 워커가 처리한다. 밀린 대조는 다음 주기 전에 버린다."""
    entry = celery_app.conf.beat_schedule["reconcile-balances"]
    assert entry["task"] in celery_app.tasks
    assert "queue" not in entry["options"]
    assert entry["options"]["expires"] < entry["schedule"]
    assert timedelta(seconds=entry["schedule"]) >= CONFIRM_AFTER
