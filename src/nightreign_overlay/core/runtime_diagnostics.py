"""Low-volume, crash-persistent evidence separate from the user-facing log level."""

from __future__ import annotations

import json
import logging
import ntpath
import os
import re
import sys
import threading
import time
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

_logger = logging.getLogger("nightreign_overlay.diagnostics.events")
_logger.propagate = False
_snapshots: set[str] = set()
_recent: dict[str, tuple[float, int]] = {}
_lock = threading.Lock()


def setup_events(directory: Path) -> None:
    for handler in list(_logger.handlers):
        _logger.removeHandler(handler)
        handler.close()
    _snapshots.clear()
    _recent.clear()
    _logger.setLevel(logging.INFO)
    _logger.addHandler(
        RotatingFileHandler(
            directory / "diagnostics.jsonl", maxBytes=512 * 1024, backupCount=2, delay=True, encoding="utf-8"
        )
    )


def event(kind: str, **fields: object) -> None:
    if not _logger.handlers:
        return
    context = {"utc": datetime.now(UTC).isoformat(), "pid": os.getpid(), "event": kind}
    try:
        _logger.info(json.dumps({**context, **fields}, separators=(",", ":"), allow_nan=False))
    except (OSError, ValueError, TypeError, RecursionError, OverflowError):
        # Never turn an optional diagnostic into an application failure.
        return


def occasional_event(kind: str, *, bucket: str = "", **fields: object) -> None:
    """Bound repeated worker failures and rapidly alternating states by event category."""
    if not _logger.handlers:
        return
    key = kind + "/" + bucket
    now = time.monotonic()
    with _lock:
        previous, skipped = _recent.get(key, (float("-inf"), 0))
        if now - previous < 30:
            _recent[key] = previous, skipped + 1
            return
        _recent[key] = now, 0
    event(kind, suppressed=skipped, **fields)


def helper_error(kind: str, data: bytes) -> None:
    """Extract only .NET exception identifiers and HRESULTs from the helper's private stream."""
    if not data:
        return
    text = data[:4096].decode("utf-8", errors="replace")
    exceptions = re.findall(r"\b(?:System\.)?[A-Za-z.]{1,96}Exception\b", text)
    codes = re.findall(r"\b0[xX][0-9a-fA-F]{8}\b", text)
    occasional_event(kind, bytes_read=len(data), exceptions=exceptions[:4], codes=codes[:4])


def module_origin(path: str, executable: str) -> str:
    """Retain known installation roots and product names without personal directories."""
    path = ntpath.normpath(path)
    roots = [
        ("app", ntpath.dirname(executable)),
        ("windows", os.environ.get("SYSTEMROOT", r"C:\Windows")),
        ("program_files", os.environ.get("PROGRAMW6432", r"C:\Program Files")),
        ("program_files_x86", os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")),
    ]
    for label, root in roots:
        if not root:
            continue
        prefix = ntpath.normpath(root).rstrip("\\") + "\\"
        if path.casefold().startswith(prefix.casefold()):
            relative = path[len(prefix) :].replace("\\", "/")
            return f"{label}/{relative}"
    return "external"


def snapshot_tls(stage: str) -> None:
    """Only observe mapped images. Calling QSslSocket here could initialize TLS itself."""
    if sys.platform != "win32" or stage in _snapshots or not _logger.handlers:
        return
    _snapshots.add(stage)
    try:
        from nightreign_overlay.platforms.windows_modules import file_version, loaded_modules

        modules = []
        for path in loaded_modules():
            name = ntpath.basename(path).lower()
            if name.startswith(("libcrypto", "libssl", "_ssl.", "_hashlib.")) or name in {
                "qt6network.dll",
                "qopensslbackend.dll",
                "qschannelbackend.dll",
                "qcertonlybackend.dll",
            }:
                modules.append(
                    {
                        "name": name,
                        "origin": module_origin(path, sys.executable),
                        "version": file_version(path),
                    }
                )
        event("tls_modules", stage=stage, modules=modules)
    except Exception as error:
        # An unavailable API or a module disappearing during enumeration must not break networking.
        event("tls_modules", stage=stage, error=type(error).__name__, code=getattr(error, "winerror", None))
