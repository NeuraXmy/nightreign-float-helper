"""Low-volume, crash-persistent evidence separate from the user-facing log level."""

from __future__ import annotations

import json
import logging
import ntpath
import os
import sys
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

_logger = logging.getLogger("nightreign_overlay.diagnostics.events")
_logger.propagate = False
_snapshots: set[str] = set()


def setup_events(directory: Path) -> None:
    for handler in list(_logger.handlers):
        _logger.removeHandler(handler)
        handler.close()
    _snapshots.clear()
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
    _logger.info(json.dumps({**context, **fields}, separators=(",", ":")))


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
