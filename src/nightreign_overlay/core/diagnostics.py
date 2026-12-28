"""Build a local diagnostic archive without depending on the UI."""

from __future__ import annotations

import json
import logging
import os
import platform
import stat
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import yaml
from PIL import Image

from nightreign_overlay.core.crash_diagnostics import FATAL_LOG_PATTERN, read_windows_application_errors
from nightreign_overlay.core.log import ROOT_LOGGER_NAME
from nightreign_overlay.core.native_dumps import scan_native_dumps
from nightreign_overlay.meta import APP_ID, APP_VERSION


@dataclass(frozen=True)
class DiagnosticArchive:
    path: Path
    file_count: int
    skipped: tuple[str, ...]


def create_diagnostic_archive(
    data_directory: Path,
    destination: Path,
    description: str,
    attachments: tuple[Path, ...] = (),
    helper_directory: Path | None = None,
    *,
    settings: dict[str, Any] | None = None,
    runtime: dict[str, Any] | None = None,
    include_native_dumps: bool = True,
) -> DiagnosticArchive:
    """Export a settings snapshot, diagnostic evidence and explicitly selected images.

    Diagnostic retention may remove a file during export. Such files are listed in
    manifest.json and the result, while missing or invalid explicit attachments fail
    the export so the user can correct their selection. Original files are untouched.
    """
    for handler in logging.getLogger(ROOT_LOGGER_NAME).handlers:
        handler.flush()
    root = data_directory.resolve()
    destination = destination.resolve()
    if destination == (root / "settings.yaml").resolve():
        raise ValueError("The archive destination would overwrite the application settings")
    sources: list[tuple[Path, str, bool]] = []
    issues: list[dict[str, Any]] = []
    groups: dict[str, dict[str, Any]] = {}
    skipped: list[str] = []

    def issue(name: str, stage: str, error: Exception) -> None:
        skipped.append(name)
        group = "p2p_helper/identity" if name.startswith("p2p_helper/") else name.split("/", 1)[0]
        if group in groups and groups[group]["status"] == "ok":
            groups[group]["status"] = "incomplete"
        issues.append(
            {
                "source": name,
                "stage": stage,
                "error": type(error).__name__,
                "errno": getattr(error, "errno", None),
                "winerror": getattr(error, "winerror", None),
            }
        )

    def collect(group: str, directory: Path) -> None:
        summary = groups[group] = {"status": "ok", "files": 0, "bytes": 0}
        try:
            directory = directory.parent.resolve() / directory.name
            if directory.is_symlink() or directory.resolve() != directory.absolute():
                summary["status"] = "redirected"
                return
            directory.stat()
        except FileNotFoundError:
            summary["status"] = "missing"
            return
        except OSError as error:
            summary["status"] = "unreadable"
            issue(group, "stat", error)
            return

        def scan_error(error: OSError) -> None:
            summary["status"] = "incomplete"
            name = group
            if error.filename and Path(error.filename).is_relative_to(directory):
                name = (Path(group) / Path(error.filename).relative_to(directory)).as_posix()
            issue(name, "scan", error)

        for current, directories, files in os.walk(directory, followlinks=False, onerror=scan_error):
            current_path = Path(current)
            if group == "crashes":
                directories.clear()
            for child in sorted(directories.copy()):
                path = current_path / child
                try:
                    if not path.is_symlink() and path.resolve() == path.absolute():
                        continue
                except OSError as error:
                    scan_error(error)
                directories.remove(child)
            directories.sort()
            for filename in sorted(files):
                source = current_path / filename
                if group == "capture-tests" and source.suffix.lower() == ".tmp":
                    continue
                if group in ("commendations", "p2p_helper/identity") and source.suffix.lower() != ".json":
                    continue
                if group == "crashes" and not source.match(FATAL_LOG_PATTERN):
                    continue
                name = (Path(group) / source.relative_to(directory)).as_posix()
                try:
                    info = source.lstat()
                    if not stat.S_ISREG(info.st_mode) or source.resolve() != source.absolute():
                        continue
                    if group == "crashes" and not info.st_size:
                        continue
                    sources.append((source, name, False))
                    if group == "crashes" and source.with_suffix(".json").name in files:
                        source = source.with_suffix(".json")
                        name = Path(name).with_suffix(".json").as_posix()
                        if stat.S_ISREG(source.lstat().st_mode) and source.resolve() == source.absolute():
                            sources.append((source, name, False))
                except OSError as error:
                    issue(name, "stat", error)

    for group in ("logs", "debug", "capture-tests", "commendations", "map_issue_reports", "crashes"):
        collect(group, root / group)
    dumps = scan_native_dumps(root / "crashes" / "native")
    if include_native_dumps:
        for source in dumps.selected:
            sources.append((source, source.relative_to(root).as_posix(), False))
    # The native helper has a separate LocalAppData root (JSON only).
    helper = helper_directory if helper_directory is not None else root / "identity"
    collect("p2p_helper/identity", helper)
    if any(source == destination for source, _, _ in sources):
        raise ValueError("The archive destination would overwrite a diagnostic source file")
    for index, source in enumerate(attachments, start=1):
        if source.resolve() == destination:
            raise ValueError("The archive destination would overwrite an attachment")
        with Image.open(source) as image:
            image.verify()
        sources.append((source, f"attachments/{index:03d}_{source.name}", True))

    application_errors = read_windows_application_errors()
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".diagnostics-", suffix=".tmp", dir=destination.parent
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    included: list[str] = []
    try:
        with ZipFile(
            temporary, "w", compression=ZIP_DEFLATED, compresslevel=6, strict_timestamps=False
        ) as archive:
            archive.writestr("problem.txt", description)
            if runtime is not None:
                try:
                    data = json.dumps(runtime, ensure_ascii=False, indent=2, allow_nan=False).encode()
                except (TypeError, ValueError, OverflowError, RecursionError) as error:
                    issue("runtime.json", "serialize", error)
                else:
                    archive.writestr("runtime.json", data)
                    included.append("runtime.json")
            if settings is not None:
                try:
                    data = yaml.safe_dump(settings, allow_unicode=True, sort_keys=False).encode()
                except (yaml.YAMLError, TypeError, ValueError, RecursionError) as error:
                    issue("settings.yaml", "serialize", error)
                else:
                    archive.writestr("settings.yaml", data)
                    included.append("settings.yaml")
            if application_errors is not None:
                name = "crashes/windows-application-errors.json"
                archive.writestr(name, json.dumps(application_errors, ensure_ascii=False, indent=2))
                included.append(name)
            for source, name, required in sources:
                if name.startswith("crashes/native/") and not dumps.ready_to_write(source):
                    skipped.append(name)
                    continue
                if not required and not name.startswith("crashes/native/"):
                    # Recheck after the Windows event query, which can take several seconds.
                    try:
                        if not stat.S_ISREG(source.lstat().st_mode) or source.resolve() != source.absolute():
                            issue(name, "changed", ValueError())
                            continue
                    except OSError as error:
                        issue(name, "stat", error)
                        continue
                try:
                    # Stream files rather than loading potentially large logs into RAM.
                    # ZipFile.write opens the source before creating its archive member.
                    compression = (
                        ZIP_STORED
                        if source.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".gif"}
                        else ZIP_DEFLATED
                    )
                    archive.write(source, name, compress_type=compression)
                except OSError as error:
                    # Only skip identifiable input errors before an entry has been written.
                    if (
                        required
                        or not error.filename
                        or Path(error.filename) != source
                        or name in archive.NameToInfo
                    ):
                        raise
                    if name.startswith("crashes/native/"):
                        dumps.skipped[source.name] = (
                            "disappeared" if isinstance(error, FileNotFoundError) else "unreadable"
                        )
                    issue(name, "read", error)
                    continue
                included.append(name)
                group = "p2p_helper/identity" if name.startswith("p2p_helper/") else name.split("/", 1)[0]
                if group in groups:
                    groups[group]["files"] += 1
                    groups[group]["bytes"] += archive.getinfo(name).file_size
            archive.writestr(
                "manifest.json",
                json.dumps(
                    {
                        "schema_version": 1,
                        "app_id": APP_ID,
                        "app_version": APP_VERSION,
                        "created_at": datetime.now().astimezone().isoformat(),
                        "system": platform.system(),
                        "system_release": platform.release(),
                        "system_version": platform.version(),
                        "architecture": platform.machine(),
                        "python": platform.python_version(),
                        "files": included,
                        "skipped_files": skipped,
                        "source_groups": groups,
                        "snapshot_errors": {
                            key: runtime[key]
                            for key in ("snapshot_error", "settings_snapshot_error")
                            if runtime and isinstance(runtime.get(key), str)
                        },
                        "issues": issues,
                        "native_dumps": dumps.summary(include_native_dumps, included),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            )
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return DiagnosticArchive(destination, len(included), tuple(skipped))
