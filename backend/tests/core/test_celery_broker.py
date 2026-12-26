"""Celery가 쓰는 kombu와 redis-py의 버전이 맞는지 본다.

버전이 어긋나면 import는 되지만 브로커에 연결할 때 워커가 바로 종료된다(kombu 5.7.0과 redis 5.0.8).
"""

import os

import pytest
from kombu import Connection

REDIS_URL = os.environ.get("QUANTPILOT_TEST_REDIS_URL")


@pytest.mark.skipif(not REDIS_URL, reason="QUANTPILOT_TEST_REDIS_URL not set")
def test_kombu_can_consume_from_redis():
    with Connection(REDIS_URL) as connection:
        with connection.SimpleQueue("kombu-version-check") as queue:
            queue.put({"ok": True})
            assert queue.get(timeout=5).payload == {"ok": True}
            queue.clear()
