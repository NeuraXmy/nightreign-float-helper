"""Report the start and end of a repeated background failure."""

import logging
from time import monotonic

from nightreign_overlay.core.runtime_diagnostics import event


class FailureStreak:
    def __init__(self, logger: logging.Logger, operation: str) -> None:
        self.logger = logger
        self.operation = operation
        self.count = 0
        self._reported = False
        self._last_report_at = float("-inf")
        self._started_at = 0.0

    def failed(self, reason: str, error: BaseException | None = None) -> None:
        if not self.count:
            now = monotonic()
            self._started_at = now
            self._reported = now - self._last_report_at >= 60
            if self._reported:
                event(
                    "operation_failed",
                    operation=self.operation,
                    error=type(error).__name__ if error else None,
                )
                self.logger.warning("%s failed: %s", self.operation, reason, exc_info=error)
                self._last_report_at = now
        self.count += 1

    def recovered(self, *, message: str = "recovered") -> None:
        if self.count:
            if self._reported:
                event(
                    "operation_recovered",
                    operation=self.operation,
                    attempts=self.count,
                    duration_ms=round((monotonic() - self._started_at) * 1000),
                )
                self.logger.info("%s %s after %d failed attempts", self.operation, message, self.count)
            self.count = 0
