"""주문 처리 지표.

주문은 Celery 워커에서 처리되고 지표를 읽는 곳은 API 프로세스라, 프로세스 간에 공유되는 Redis 해시
(`metrics:counters`)에 카운터를 쌓는다 (RedisOrderMetrics). 시세 릴레이처럼 API 프로세스 안에서만
일어나는 고빈도 이벤트는 Redis 왕복 없이 프로세스 메모리(LocalCounters)에 센다.
GET /api/v1/metrics가 둘을 Prometheus 텍스트 형식으로 합쳐 보여준다.

지표 기록은 best-effort다 — 실패해도 예외를 올리지 않는다 (주문 처리를 멈추면 안 된다).
"""

import asyncio
from collections import defaultdict
from collections.abc import Callable

from app.core.logging import get_logger

logger = get_logger(__name__)

_REDIS_KEY = "metrics:counters"
_REDIS_TIMEOUT_SECONDS = 0.5


def _key(name: str, labels: dict[str, str]) -> str:
    if not labels:
        return name
    inner = ",".join(f'{k}="{labels[k]}"' for k in sorted(labels))
    return f"{name}{{{inner}}}"


class LocalCounters:
    def __init__(self) -> None:
        self._values: dict[str, float] = defaultdict(float)

    def inc(self, name: str, amount: float = 1, **labels: str) -> None:
        self._values[_key(name, labels)] += amount

    def snapshot(self) -> dict[str, float]:
        return {k: (int(v) if float(v).is_integer() else v) for k, v in self._values.items()}


metrics = LocalCounters()


def _default_redis():
    from app.db.redis import get_redis

    return get_redis()


class RedisOrderMetrics:
    def __init__(self, get_redis: Callable = _default_redis) -> None:
        self._get_redis = get_redis

    async def incr(self, name: str, amount: float = 1, **labels: str) -> None:
        try:
            await asyncio.wait_for(
                self._get_redis().hincrbyfloat(_REDIS_KEY, _key(name, labels), amount), _REDIS_TIMEOUT_SECONDS
            )
        except Exception:
            logger.warning("failed to record metric %s", name, exc_info=True)

    async def observe(self, name: str, value: float, **labels: str) -> None:
        """합계(_sum)와 횟수(_count)만 쌓는다 — 평균 지연 = sum / count."""
        await self.incr(f"{name}_sum", value, **labels)
        await self.incr(f"{name}_count", 1, **labels)

    async def read_all(self) -> dict[str, str]:
        return await self._get_redis().hgetall(_REDIS_KEY)


def _fmt(value) -> str:
    number = float(value)
    return str(int(number)) if number.is_integer() else repr(number)


def render_prometheus(shared: dict[str, str], local: dict[str, float]) -> str:
    lines: list[str] = []
    typed: set[str] = set()
    for key in sorted({**shared, **local}):
        value = shared.get(key, local.get(key))
        name = key.split("{", 1)[0]
        if name not in typed:
            kind = "counter" if name.endswith(("_total", "_count", "_sum")) else "gauge"
            lines.append(f"# TYPE {name} {kind}")
            typed.add(name)
        lines.append(f"{key} {_fmt(value)}")
    return "\n".join(lines) + "\n"
