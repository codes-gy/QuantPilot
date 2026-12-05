import json
import logging
import os
import sys
from datetime import UTC, datetime

# LogRecord가 기본으로 가진 속성. 이 밖의 속성은 logger.info(..., extra={...})로 넘긴 필드다.
_RESERVED = set(logging.LogRecord("", 0, "", 0, "", None, None).__dict__) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    """한 줄에 JSON 객체 하나. extra로 넘긴 필드(event, client_order_id 등)를 그대로 키로 남긴다."""

    def format(self, record: logging.LogRecord) -> str:
        data = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith("_"):
                data[key] = value
        if record.exc_info:
            data["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(data, ensure_ascii=False, default=repr)


def configure_logging(level: str = "INFO", fmt: str | None = None) -> None:
    """로깅 설정.

    fmt(없으면 환경변수 LOG_FORMAT)가 "json"이면 한 줄 JSON(구조화 로그), 아니면 사람이 읽는 텍스트.
    주문 제출/체결/거부 등 감사 추적이 필요한 이벤트는 logger.info(..., extra={"event": ...}) 형태로 남겨,
    JSON 로그에서 event·client_order_id로 바로 찾을 수 있게 한다.
    """
    fmt = (fmt or os.environ.get("LOG_FORMAT", "text")).lower()
    handler = logging.StreamHandler(sys.stdout)
    if fmt == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
