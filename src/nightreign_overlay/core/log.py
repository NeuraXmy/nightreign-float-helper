"""Logging setup.

Modules obtain a logger with ``log = get_logger(__name__)``; everything below the ``nightreign_overlay``
namespace is written to the console and to a daily rotating file in the user log directory.
"""

from __future__ import annotations

import logging
import sys
import threading
from logging.handlers import RotatingFileHandler, TimedRotatingFileHandler
from pathlib import Path
from types import TracebackType

from nightreign_overlay.core.runtime_diagnostics import event, setup_events

ROOT_LOGGER_NAME = "nightreign_overlay"
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")

_FORMAT = "%(asctime)s [%(process)d:%(threadName)s] [%(levelname)s] %(name)s: %(message)s"


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


def setup_worker_logging(filename: str) -> None:
    """Keep helper processes out of the GUI's rotating app.log and diagnostics stream."""
    from nightreign_overlay.core.paths import log_dir

    logger = get_logger(ROOT_LOGGER_NAME)
    logger.setLevel(logging.INFO)
    try:
        handler = RotatingFileHandler(
            log_dir() / filename, maxBytes=512 * 1024, backupCount=2, encoding="utf-8"
        )
    except OSError:
        # A full or unavailable log directory must not prevent recovery.
        return
    handler.setFormatter(logging.Formatter(_FORMAT))
    logger.addHandler(handler)


def setup_logging(log_dir: Path, level: str = "INFO") -> None:
    """Configure console + rotating file handlers and route uncaught exceptions to the log."""
    root = logging.getLogger(ROOT_LOGGER_NAME)
    root.handlers.clear()
    root.propagate = False
    set_log_level(level)

    formatter = logging.Formatter(_FORMAT)

    # Windowed PyInstaller builds have no stderr.
    if sys.stderr is not None:
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(formatter)
        root.addHandler(console)

    file_handler = TimedRotatingFileHandler(
        log_dir / "app.log", when="midnight", backupCount=14, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)
    setup_events(log_dir)

    _install_exception_hooks()


def set_log_level(level: str) -> None:
    logging.getLogger(ROOT_LOGGER_NAME).setLevel(level if level in LOG_LEVELS else "INFO")


def _install_exception_hooks() -> None:
    log = get_logger(ROOT_LOGGER_NAME)

    def excepthook(exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        event("uncaught_exception", error=exc_type.__name__, thread=threading.get_native_id())
        log.critical("Uncaught exception", exc_info=(exc_type, exc, tb))

    def thread_excepthook(args: threading.ExceptHookArgs) -> None:
        if args.exc_value is not None:
            event("uncaught_thread_exception", error=args.exc_type.__name__, thread=threading.get_native_id())
            log.critical(
                "Uncaught exception in thread %s",
                args.thread.name if args.thread else "?",
                exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
            )

    sys.excepthook = excepthook
    threading.excepthook = thread_excepthook
