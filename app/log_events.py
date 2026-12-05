import json
import logging
from datetime import datetime, timezone


def configure_logging() -> None:
    logger = logging.getLogger("hotel_booking")
    logger.setLevel(logging.INFO)
    if not logger.hasHandlers():
        logger.addHandler(logging.StreamHandler())


def log_event(logger: logging.Logger, level: int, event: str, **fields: object) -> None:
    logger.log(level, json.dumps({
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "level": logging.getLevelName(level),
        "logger": logger.name,
        "event": event,
        **{name: value for name, value in fields.items() if value is not None},
    }, separators=(",", ":")))
