"""Logging setup utilities for stdout, rotating file handlers, and syslog."""

import logging
import logging.handlers
import sys
from logging.handlers import SysLogHandler
from typing import Optional

LOG_FORMAT_DEFAULT = "%(asctime)s | %(name)s | %(levelname)s | %(message)s"
LOG_ROTATION_PARAMS = {
    "when": "D",
    "interval": 5,
    "backupCount": 20,
    "encoding": "utf-8",
}


def _resolve_syslog_address() -> tuple[str, int] | str:
    """Return platform-appropriate syslog address socket or socket tuple."""
    if sys.platform.startswith("linux"):
        return "/dev/log"
    elif sys.platform == "darwin":
        return "/var/run/syslog"
    # Fallback for Windows or network syslog daemons over UDP
    return ("localhost", 514)


def _has_handler_type(logger: logging.Logger, handler_class: type) -> bool:
    """Check if logger already has an attached handler of target type."""
    return any(isinstance(h, handler_class) for h in logger.handlers)


def setup_logger(
    name: Optional[str] = None,
    level: int = logging.INFO,
) -> logging.Logger:
    """Retrieve or create a logger instance with specified minimum log level."""
    logger = logging.getLogger(name)
    logger.setLevel(level)
    return logger


def log_to_file(
    logger: logging.Logger,
    filename: str,
    log_level: int = logging.INFO,
    fmt: str = LOG_FORMAT_DEFAULT,
) -> None:
    """Attach a TimedRotatingFileHandler to the logger."""
    if _has_handler_type(logger, logging.handlers.TimedRotatingFileHandler):
        return

    formatter = logging.Formatter(fmt)
    fh = logging.handlers.TimedRotatingFileHandler(
        filename, **LOG_ROTATION_PARAMS
    )
    fh.setFormatter(formatter)
    fh.setLevel(log_level)
    logger.addHandler(fh)


def log_to_syslog(
    logger: logging.Logger,
    log_level: int = logging.INFO,
    facility: int = SysLogHandler.LOG_LOCAL6,
    fmt: str = LOG_FORMAT_DEFAULT,
) -> None:
    """Attach a platform-aware SysLogHandler to the logger."""
    if _has_handler_type(logger, SysLogHandler):
        return

    address = _resolve_syslog_address()
    try:
        sh = SysLogHandler(address=address, facility=facility)
        sh.setFormatter(logging.Formatter(fmt))
        sh.setLevel(log_level)
        logger.addHandler(sh)
    except Exception as err:
        logger.warning("Failed to initialize SysLogHandler at %s: %s", address, err)


def log_to_stdout(
    logger: logging.Logger,
    log_level: int = logging.INFO,
    fmt: str = LOG_FORMAT_DEFAULT,
) -> None:
    """Attach a StreamHandler targeting stdout to the logger."""
    print('STDOUT')
    if _has_handler_type(logger, logging.StreamHandler):
        return

    sh = logging.StreamHandler(stream=sys.stdout)
    sh.setFormatter(logging.Formatter(fmt))
    sh.setLevel(log_level)
    logger.addHandler(sh)