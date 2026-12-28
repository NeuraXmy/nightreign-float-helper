"""Fetch one anonymous Steam Community page with an installed Windows browser."""

import logging
import ntpath
import os
import re
import sys
import time
from pathlib import Path

from PyQt6.QtCore import QObject, QProcess, QProcessEnvironment, QTemporaryDir, QTimer, pyqtSignal

from nightreign_overlay.core.runtime_diagnostics import event
from nightreign_overlay.core.steam import public_profile_url
from nightreign_overlay.platforms.windows_processes import process_elevated

MAX_PAGE_BYTES = 2 * 1024 * 1024
_STDERR_LIMIT = 8192
logger = logging.getLogger(__name__)


def diagnostic_message(message: str) -> str:
    """Keep a short error excerpt, excluding URLs, account IDs, paths and sensitive lines."""
    lines = []
    for line in message[:_STDERR_LIMIT].splitlines():
        if re.search(r"(?i)cookie|authorization|password|token|bearer|secret|--user-data-dir", line):
            continue
        line = re.sub(r"(?i)\b[\w+-]{1,20}://\S+|\d{17}|(?<!\S)\S+@\S+", "<redacted>", line)
        line = re.sub(r'(?:[a-zA-Z]:[\\/]|\\\\|/(?:Users|home|tmp)/)[^"\r\n]*', "<path>", line)
        if line.strip():
            lines.append(line.strip())
    return " | ".join(lines)[:1024]


def installed_browser() -> str | None:
    if sys.platform == "win32":
        for folder in ("ProgramFiles(x86)", "ProgramW6432", "ProgramFiles"):
            root = os.environ.get(folder)
            if root:
                for relative in (
                    "Microsoft/Edge/Application/msedge.exe",
                    "Google/Chrome/Application/chrome.exe",
                ):
                    candidate = Path(root) / relative
                    if candidate.is_file():
                        return str(candidate)
    return None


class BrowserPage(QObject):
    finished = pyqtSignal(bytes, str)

    def __init__(self, parent):
        super().__init__(parent)
        self.profile = QTemporaryDir()
        self.process = QProcess(self)
        environment = QProcessEnvironment.systemEnvironment()
        # The overlay's DPI compatibility shim prevents headless Edge from starting.
        layers = environment.value("__COMPAT_LAYER").split()
        if any(layer.lower() == "highdpiaware" for layer in layers):
            remaining = [layer for layer in layers if layer.lower() != "highdpiaware"]
            if remaining:
                environment.insert("__COMPAT_LAYER", " ".join(remaining))
            else:
                environment.remove("__COMPAT_LAYER")
            self.process.setProcessEnvironment(environment)
        self.request_id = 0
        self._stderr = bytearray()
        self._stderr_bytes = 0
        self._started_at = 0.0
        self._child_pid = 0
        self._error_name = ""
        self._error_message = ""
        self.process.started.connect(self._started)
        self.process.readyReadStandardError.connect(self._read_stderr)
        self.process.readyReadStandardOutput.connect(self._read)
        self.process.finished.connect(self._finish)
        self.process.errorOccurred.connect(self._error)
        self.deadline = QTimer(self)
        self.deadline.setSingleShot(True)
        self.deadline.timeout.connect(lambda: self.abort("browser_timeout"))
        self.data = bytearray()
        self.reason = ""
        self.done = False

    def start(self, executable: str, target: str) -> None:
        self._started_at = time.monotonic()
        url = public_profile_url(target)
        version = None
        if sys.platform == "win32":
            from nightreign_overlay.platforms.windows_modules import file_version

            version = file_version(executable)
        event(
            "browser_start",
            request=self.request_id,
            browser=ntpath.basename(executable),
            parent_elevated=process_elevated(os.getpid()) if sys.platform == "win32" else None,
            version=version,
            profile_valid=self.profile.isValid(),
            timeout_ms=15_000,
        )
        if not self.profile.isValid() or url is None:
            self.reason = "browser_setup_failed"
            self._finish()
            return
        self.deadline.start(15_000)
        self.process.start(
            executable,
            [
                "--headless",
                "--disable-gpu",
                "--disable-extensions",
                "--disable-background-networking",
                "--disable-sync",
                "--disable-component-update",
                "--no-first-run",
                "--blink-settings=imagesEnabled=false",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE steamcommunity.com",
                "--user-data-dir=" + self.profile.path(),
                "--dump-dom",
                url,
            ],
        )

    def abort(self, reason: str = "cancelled") -> None:
        self.reason = reason
        self.process.kill()

    def _started(self) -> None:
        self._child_pid = self.process.processId()
        event(
            "browser_started",
            request=self.request_id,
            child_pid=self._child_pid,
            child_elevated=process_elevated(self._child_pid) if sys.platform == "win32" else None,
            elapsed_ms=round((time.monotonic() - self._started_at) * 1000),
        )

    def _read_stderr(self) -> None:
        chunk = self.process.readAllStandardError()
        self._stderr_bytes += len(chunk)
        if len(self._stderr) < _STDERR_LIMIT:
            self._stderr.extend(bytes(chunk[: _STDERR_LIMIT - len(self._stderr)]))

    def _read(self) -> None:
        if self.reason:
            return
        chunk = self.process.read(MAX_PAGE_BYTES + 1 - len(self.data))
        if chunk:
            self.data.extend(chunk)
        if len(self.data) > MAX_PAGE_BYTES:
            self.abort("page_too_large")

    def _error(self, error) -> None:
        self._error_name = error.name
        self._error_message = diagnostic_message(self.process.errorString())
        if error == QProcess.ProcessError.FailedToStart:
            self.reason = "browser_start_failed"
            self._finish()

    def _finish(self) -> None:
        if self.done:
            return
        self.done = True
        self.deadline.stop()
        self._read()
        self._read_stderr()
        if not self.reason and (self.process.exitCode() or not self.data):
            self.reason = "browser_load_failed"
        event(
            "browser_exit",
            request=self.request_id,
            child_pid=self._child_pid,
            elapsed_ms=round((time.monotonic() - self._started_at) * 1000),
            reason=self.reason or "output",
            error=self._error_name,
            message=self._error_message,
            exit_code=self.process.exitCode() if self._child_pid else None,
            exit_status=self.process.exitStatus().name if self._child_pid else None,
            stdout_bytes=len(self.data),
            stderr_bytes=self._stderr_bytes,
            stderr=diagnostic_message(self._stderr.decode("utf-8", errors="replace")),
            stderr_truncated=self._stderr_bytes > _STDERR_LIMIT,
        )
        if self.profile.isValid() and not self.profile.remove():
            logger.warning("Steam playtime browser temporary profile cleanup failed")
        self.finished.emit(bytes(self.data) if not self.reason else b"", self.reason)
        self.deleteLater()
