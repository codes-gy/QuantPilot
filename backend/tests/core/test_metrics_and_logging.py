"""관측성: 구조화(JSON) 로그와 주문 처리 지표 (4차 과제)."""

import json
import logging
import os

import pytest

from app.core.logging import JsonFormatter, configure_logging
from app.core.metrics import LocalCounters, RedisOrderMetrics, render_prometheus


def _record(msg: str, **extra) -> logging.LogRecord:
    record = logging.LogRecord("app.test", logging.INFO, __file__, 1, msg, None, None)
    for k, v in extra.items():
        setattr(record, k, v)
    return record


def test_json_formatter_emits_one_json_object_with_extra_fields():
    line = JsonFormatter().format(_record("order submitted", event="order_submitted", client_order_id="c1", quantity=10))
    data = json.loads(line)
    assert data["message"] == "order submitted"
    assert data["level"] == "INFO"
    assert data["logger"] == "app.test"
    assert data["event"] == "order_submitted"
    assert data["client_order_id"] == "c1"
    assert data["quantity"] == 10
    assert "timestamp" in data


def test_json_formatter_includes_exception_and_survives_unserializable_extra():
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = _record("failed", obj=object())
        record.exc_info = sys.exc_info()
    data = json.loads(JsonFormatter().format(record))
    assert "ValueError: boom" in data["exc_info"]
    assert data["obj"].startswith("<object")


def test_configure_logging_uses_json_when_asked(monkeypatch):
    root = logging.getLogger()
    saved = root.handlers[:]
    try:
        configure_logging(fmt="json")
        assert any(isinstance(h.formatter, JsonFormatter) for h in root.handlers)
        configure_logging(fmt="text")
        assert not any(isinstance(h.formatter, JsonFormatter) for h in root.handlers)
    finally:
        root.handlers = saved


def test_render_prometheus_text():
    text = render_prometheus(
        {'orders_total{mode="paper",outcome="filled",side="buy"}': "3", "order_broker_seconds_sum{mode=\"paper\"}": "0.5"},
        {'price_ticks_sent_total': 7},
    )
    assert 'orders_total{mode="paper",outcome="filled",side="buy"} 3' in text
    assert 'order_broker_seconds_sum{mode="paper"} 0.5' in text
    assert "price_ticks_sent_total 7" in text
    assert "# TYPE orders_total counter" in text


def test_local_counters_label_keys_are_sorted():
    c = LocalCounters()
    c.inc("x_total", b="2", a="1")
    c.inc("x_total", a="1", b="2")
    assert c.snapshot() == {'x_total{a="1",b="2"}': 2}


class _BrokenRedis:
    async def hincrbyfloat(self, *args):
        raise ConnectionError("redis down")


async def test_metrics_failure_never_raises():
    """지표 기록 실패가 주문 처리를 멈추면 안 된다."""
    await RedisOrderMetrics(get_redis=lambda: _BrokenRedis()).incr("orders_total", mode="paper")


@pytest.mark.skipif(not os.environ.get("QUANTPILOT_TEST_REDIS_URL"), reason="needs QUANTPILOT_TEST_REDIS_URL")
async def test_metrics_are_shared_across_processes_through_redis():
    from redis.asyncio import Redis

    redis = Redis.from_url(os.environ["QUANTPILOT_TEST_REDIS_URL"], decode_responses=True)
    await redis.delete("metrics:counters")
    worker = RedisOrderMetrics(get_redis=lambda: redis)
    await worker.incr("orders_total", mode="paper", side="buy", outcome="filled")
    await worker.incr("orders_total", mode="paper", side="buy", outcome="filled")
    await worker.observe("order_broker_seconds", 0.25, mode="paper")
    fields = await RedisOrderMetrics(get_redis=lambda: redis).read_all()
    await redis.aclose()
    assert fields['orders_total{mode="paper",outcome="filled",side="buy"}'] == "2"
    assert float(fields['order_broker_seconds_sum{mode="paper"}']) == 0.25
    assert fields['order_broker_seconds_count{mode="paper"}'] == "1"


def test_metrics_endpoint_requires_login_and_serves_prometheus_text(monkeypatch):
    from fastapi.testclient import TestClient

    from app.core import metrics_router
    from app.core.deps import get_current_user
    from app.main import app

    class _FakeShared:
        async def read_all(self):
            return {'orders_total{mode="paper",outcome="filled",side="buy"}': "2"}

    monkeypatch.setattr(metrics_router, "RedisOrderMetrics", _FakeShared)
    client = TestClient(app)  # lifespan(릴레이)은 띄우지 않는다
    assert client.get("/api/v1/metrics").status_code == 401

    app.dependency_overrides[get_current_user] = lambda: object()
    try:
        response = client.get("/api/v1/metrics")
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert response.status_code == 200
    assert 'orders_total{mode="paper",outcome="filled",side="buy"} 2' in response.text
