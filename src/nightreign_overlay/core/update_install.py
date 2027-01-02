"""Handoff from the download worker to a verified, independent copy of the old app."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from nightreign_overlay.core.log import get_logger
from nightreign_overlay.core.paths import DATA_DIR_ENV, user_data_dir
from nightreign_overlay.core.update_download import canonical
from nightreign_overlay.core.update_files import EXE, MANIFEST, backup, discard_backup
from nightreign_overlay.core.updates import DownloadCancellation, Release, is_newer
from nightreign_overlay.meta import APP_ID, APP_VERSION

log = get_logger(__name__)
JOB_ENV = "NROH_INSTALL_JOB"


def supported() -> bool:
    exe = Path(sys.executable)
    return bool(
        sys.platform == "win32"
        and getattr(sys, "frozen", False)
        and exe.name == EXE
        and (exe.parent / MANIFEST).is_file()
    )


def official(release: Release) -> bool:
    return canonical(release) and is_newer(release.tag, APP_VERSION)


class InvalidPatchError(ValueError):
    """Updater could not construct a valid target from this patch."""


@dataclass
class PendingInstall:
    work: Path
    archive: Path
    process: subprocess.Popen

    def commit(self) -> None:
        if self.process.poll() is not None or (self.work / "cancel").exists():
            raise OSError("Installer exited")
        (self.work / "commit").touch(exist_ok=False)
        log.info("Committed installer handoff: %s", self.work)

    def cancel(self) -> None:
        with suppress(OSError):
            (self.work / "cancel").touch(exist_ok=False)
            threading.Thread(target=self._discard_cancelled, daemon=True).start()

    def _discard_cancelled(self) -> None:
        with suppress(OSError, subprocess.TimeoutExpired):
            self.process.wait(timeout=300)
            if not (self.work / "commit").exists():
                discard_backup(self.work)


def prepare(
    release: Release, archive: Path, cancellation: DownloadCancellation, failure_message: str
) -> PendingInstall:
    from nightreign_overlay.core.i18n import tr

    if not supported() or not official(release) or not cancellation.checksum:
        raise ValueError("Not an official Windows update")
    root = Path(sys.executable).parent
    data = user_data_dir().resolve()
    backups = data / "backups"
    backups.mkdir(exist_ok=True)
    if backups.resolve() != backups:
        raise ValueError("Unexpected backup directory")
    work = Path(tempfile.mkdtemp(prefix=f"{APP_ID}-backup-{APP_VERSION}-", dir=backups))
    previous = work / "previous"
    try:
        log.info("Backing up %s before installing %s in %s", APP_VERSION, release.tag, previous)
        backup(root, previous, cancellation.check)
        cancellation.check()
    except Exception:
        discard_backup(work)
        with suppress(OSError):
            work.rmdir()
        raise
    job = dict(
        root=str(root),
        pid=os.getpid(),
        data=str(data),
        tag=release.tag,
        archive=str(archive.absolute()),
        checksum=cancellation.checksum,
        patch=archive.name in release.patches,
        args=[a for a in sys.argv[1:] if a in {"--game-launched", "--minimized", "--debug"}],
        failure=failure_message,
        watcher_failure=tr("updates.watcher_failed"),
    )
    try:
        process = subprocess.Popen(
            [str(previous / EXE), "--install-update"],
            cwd=previous,
            env={
                **os.environ,
                **({DATA_DIR_ENV: str(data)} if os.environ.get(DATA_DIR_ENV) else {}),
                JOB_ENV: json.dumps(job),
                "PYINSTALLER_RESET_ENVIRONMENT": "1",
            },
        )
    except OSError:
        discard_backup(work)
        raise
    pending = PendingInstall(work, archive, process)
    try:
        deadline = time.monotonic() + 300
        while not (work / "ready").exists():
            cancellation.check()
            if process.poll() is not None:
                error = work / "error.txt"
                detail = (
                    error.read_text(encoding="utf-8")
                    if error.exists()
                    else f"Installer exited ({process.returncode})"
                )
                if (work / "no-space").exists():
                    raise OSError(errno.ENOSPC, detail)
                if (work / "access-denied").exists():
                    raise PermissionError(detail)
                if (work / "patch-invalid").exists():
                    raise InvalidPatchError(detail)
                raise OSError(f"{detail} ({work})")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Installer preparation timed out ({work})")
            time.sleep(0.15)
        log.info("Installer ready for %s: %s", release.tag, work)
        return pending
    except Exception:
        pending.cancel()
        raise
