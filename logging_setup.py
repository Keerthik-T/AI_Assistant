"""Central logging setup with rotating file handler and PII/secret redaction."""

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional, Union

from guardrails import PIIRedactor


class RedactingFilter(logging.Filter):
    """Redacts PII and secret tokens from every log record before emission."""

    def __init__(self, redactor: Optional[PIIRedactor] = None) -> None:
        super().__init__()
        self._redactor = redactor or PIIRedactor()

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        sanitized = self._redactor.redact(message)["text"]
        record.msg = sanitized
        record.args = ()
        return True


def configure_logging(
    log_file: Optional[Union[str, Path]] = None,
    level: int = logging.INFO,
    max_bytes: int = 2 * 1024 * 1024,
    backup_count: int = 3,
    logger_name: str = "furinaos",
) -> logging.Logger:
    """Configure the central logger with a rotating file handler and RedactingFilter."""
    logger = logging.getLogger(logger_name)
    logger.setLevel(level)
    logger.propagate = False

    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    redacting_filter = RedactingFilter()
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    )

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(level)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(redacting_filter)
    logger.addHandler(stream_handler)

    if log_file is not None:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redacting_filter)
        logger.addHandler(file_handler)

    return logger


def get_logger(name: str = "furinaos") -> logging.Logger:
    """Return a child or root FurinaOS logger."""
    return logging.getLogger(name)
