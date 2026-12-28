"""Configure and discover per-executable Windows Error Reporting minidumps."""

from __future__ import annotations

import os
import re
import struct
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from nightreign_overlay.core.log import get_logger
from nightreign_overlay.meta import APP_DATA_DIR_NAME, APP_ID

log = get_logger(__name__)
_EXE = f"{APP_ID}.exe"
_REGISTRY_KEY = rf"SOFTWARE\Microsoft\Windows\Windows Error Reporting\LocalDumps\{_EXE}"
_DUMP_FOLDER = rf"%APPDATA%\{APP_DATA_DIR_NAME}\crashes\native"
_DUMP_COUNT = 5
_PRIORITY_COUNT = 3
_EXTRA_DUMPS_BUDGET = 16 * 1024 * 1024
_MAX_EXPORT_BYTES = 128 * 1024 * 1024
_DUMP_NAME = re.compile(rf"{re.escape(_EXE)}\.[1-9][0-9]*\.dmp", re.IGNORECASE)


def configure_windows_minidumps(directory: Path) -> str:
    """Create the app-specific policy once and respect an existing policy."""
    import winreg

    view = winreg.KEY_WOW64_64KEY
    expected = (
        ("DumpFolder", _DUMP_FOLDER, winreg.REG_EXPAND_SZ),
        ("DumpCount", _DUMP_COUNT, winreg.REG_DWORD),
        ("DumpType", 1, winreg.REG_DWORD),
    )
    try:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _REGISTRY_KEY, 0, winreg.KEY_READ | view) as key:
                try:
                    managed = all(
                        winreg.QueryValueEx(key, name) == (value, kind) for name, value, kind in expected
                    )
                except FileNotFoundError:
                    managed = False
                if not managed:
                    return "existing_policy"
        except FileNotFoundError:
            directory.mkdir(parents=True, exist_ok=True)
            with winreg.CreateKeyEx(
                winreg.HKEY_LOCAL_MACHINE, _REGISTRY_KEY, 0, winreg.KEY_SET_VALUE | view
            ) as key:
                for name, value, kind in expected:
                    winreg.SetValueEx(key, name, 0, kind, value)
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        log.warning("Could not configure Windows native crash dumps", exc_info=True)
        return "unavailable"
    return "configured"


@dataclass
class DumpScan:
    status: str = "ok"
    selected: dict[Path, os.stat_result] = field(default_factory=dict)
    excluded: Counter[str] = field(default_factory=Counter)
    skipped: dict[str, str] = field(default_factory=dict)

    def ready_to_write(self, path: Path) -> bool:
        expected = self.selected[path]
        try:
            current = path.stat(follow_symlinks=False)
            if (
                os.path.samestat(expected, current)
                and current.st_size == expected.st_size
                and current.st_mtime_ns == expected.st_mtime_ns
                and path.resolve() == path.absolute()
            ):
                return True
            self.skipped[path.name] = "changed"
        except FileNotFoundError:
            self.skipped[path.name] = "disappeared"
        except OSError:
            self.skipped[path.name] = "unreadable"
        return False

    def summary(self, requested: bool, included: list[str]) -> dict[str, object]:
        return {
            "directory": self.status,
            "requested": requested,
            "eligible": [path.name for path in self.selected],
            "excluded": dict(self.excluded),
            "skipped": self.skipped,
            "files": [
                {"name": path.name, "bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns}
                for path, stat in self.selected.items()
            ],
            "included": [name for name in included if name.startswith("crashes/native/")],
            "priority_files": _PRIORITY_COUNT,
            "max_files": _DUMP_COUNT,
            "extra_files_total_budget": _EXTRA_DUMPS_BUDGET,
            "max_bytes": _MAX_EXPORT_BYTES,
        }


def scan_native_dumps(directory: Path) -> DumpScan:
    """Inspect only our WER files. Keep reasons for missing evidence even when export is disabled."""
    scan = DumpScan()
    try:
        if directory.resolve() != directory.absolute():
            return DumpScan("redirected")
        candidates = []
        for path in directory.iterdir():
            if not _DUMP_NAME.fullmatch(path.name):
                continue
            try:
                if path.is_symlink() or not path.is_file():
                    scan.excluded["not_regular"] += 1
                    continue
                stat = path.stat()
                if stat.st_size > _MAX_EXPORT_BYTES:
                    scan.excluded["too_large"] += 1
                    continue
                if not _valid_dump(path, stat.st_size):
                    scan.excluded["invalid_or_incomplete"] += 1
                    continue
            except OSError:
                scan.excluded["unreadable"] += 1
                continue
            candidates.append((stat.st_mtime_ns, path, stat))
    except FileNotFoundError:
        return DumpScan("missing")
    except OSError:
        return DumpScan("unreadable")
    total_bytes = 0
    for _, path, stat in sorted(candidates, reverse=True):
        next_total = total_bytes + stat.st_size
        if len(scan.selected) >= _DUMP_COUNT:
            scan.excluded["count_limit"] += 1
        elif next_total > _MAX_EXPORT_BYTES:
            scan.excluded["size_limit"] += 1
        elif len(scan.selected) >= _PRIORITY_COUNT and next_total > _EXTRA_DUMPS_BUDGET:
            scan.excluded["extra_files_budget"] += 1
        else:
            scan.selected[path] = stat
            total_bytes = next_total
    return scan


def _valid_dump(path: Path, size: int) -> bool:
    # Require a bounded stream directory and a complete exception stream. WER may still be writing.
    with path.open("rb") as stream:
        header = stream.read(32)
        if len(header) != 32 or header[:4] != b"MDMP":
            return False
        count, directory_rva = struct.unpack_from("<II", header, 8)
        if not 0 < count <= 128 or not 32 <= directory_rva <= size - count * 12:
            return False
        stream.seek(directory_rva)
        entries = stream.read(count * 12)
        if len(entries) != count * 12:
            return False
        exception = False
        for kind, length, rva in struct.iter_unpack("<III", entries):
            if length and (rva < 32 or rva + length > size):
                return False
            if kind == 6 and length >= 168:  # ExceptionStream / MINIDUMP_EXCEPTION_STREAM
                exception = True
        return exception
