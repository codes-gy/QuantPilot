"""submit_order_task 설정 테스트."""

from app.features.trading.tasks import submit_order_task


def test_submit_order_task_does_not_auto_retry_broker_errors():
    """브로커 오류 뒤 같은 주문을 자동 재전송하지 않는다. 접수 여부를 모르는 상태에서
    재전송하면 중복 주문이 될 수 있다 — 다음 신호(새 client_order_id)가 다시 판단한다."""
    assert not getattr(submit_order_task, "autoretry_for", ())
