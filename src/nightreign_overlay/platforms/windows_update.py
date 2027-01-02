"""Windows installer process. Never load Qt or plugins while replacing the application."""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from ctypes import wintypes as wt
from pathlib import Path
from uuid import uuid4

from nightreign_overlay.core.paths import log_dir, user_data_dir
from nightreign_overlay.core.update_files import (
    EXE,
    RollbackError,
    discard_generated,
    extract,
    inventory,
    preflight,
    prune_backups,
    replace_runtime,
    verify,
)
from nightreign_overlay.core.update_install import JOB_ENV
from nightreign_overlay.core.updates import is_newer
from nightreign_overlay.meta import APP_ID, APP_NAME, APP_VERSION
from nightreign_overlay.platforms.windows_game_follow import (
    _EXITED,
    UPDATE_EVENT,
    LogonTask,
    _event,
    _kernel,
    event_exists,
)

_ACK = "NROH_UPDATE_STARTED"
_kernel.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
_kernel.OpenProcess.restype = wt.HANDLE
_kernel.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]


def _parent_matches(parent: int, root: Path) -> bool:
    size = wt.DWORD(32768)
    buffer = ctypes.create_unicode_buffer(size.value)
    if not _kernel.QueryFullProcessImageNameW(parent, 0, buffer, ctypes.byref(size)):
        return False
    return Path(buffer.value) == root / EXE


def blocked() -> bool:
    return event_exists(UPDATE_EVENT) and not os.environ.get(_ACK)


def confirm_startup() -> None:
    token = os.environ.pop(_ACK, "")
    if not re.fullmatch("[0-9a-f]{32}", token):
        return
    handle = _kernel.OpenEventW(2, False, f"Local\\{APP_ID}-{token}-{APP_VERSION}")
    if handle:
        _kernel.SetEvent(handle)
        _kernel.CloseHandle(handle)


def _restart(root: Path, args: list[str], tag: str) -> None:
    token = uuid4().hex
    ack = _event(f"Local\\{APP_ID}-{token}-{tag.removeprefix('v')}")
    try:
        process = subprocess.Popen(
            [str(root / EXE), *args],
            cwd=root,
            env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1", _ACK: token},
        )
        deadline = time.monotonic() + 90
        while process.poll() is None:
            if _kernel.WaitForSingleObject(ack, 200) == 0:
                return
            if time.monotonic() >= deadline:
                process.terminate()
                process.wait(timeout=10)
                raise TimeoutError("Startup timed out")
        raise OSError(f"Startup failed (exit {process.returncode})")
    finally:
        _kernel.CloseHandle(ack)


def _wait_commit(work: Path, parent: int) -> bool:
    (work / "ready").touch(exist_ok=False)
    deadline = time.monotonic() + 60
    while not (work / "commit").exists():
        if (work / "cancel").exists() or time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    if _kernel.WaitForSingleObject(parent, 60000) != 0:
        raise TimeoutError("The old application is still running")
    return True


def _record(work: Path, exc: Exception) -> None:
    with suppress(OSError), (work / "error.txt").open("x", encoding="utf-8") as stream:
        stream.write(f"{type(exc).__name__}: {exc}")
    with (
        suppress(OSError),
        (log_dir() / f"update-{time.time_ns()}.log").open("x", encoding="utf-8") as stream,
    ):
        stream.write(f"{APP_VERSION} / {type(exc).__name__}: {exc}")


def install() -> int:
    if JOB_ENV not in os.environ:
        return 1
    job = json.loads(os.environ.pop(JOB_ENV))
    previous = Path(sys.executable).parent
    work = previous.parent
    root = Path(job["root"])
    data = user_data_dir().resolve()
    if (
        previous.name != "previous"
        or Path(job["data"]) != data
        or work.parent != data / "backups"
        or work.resolve() != work
        or job["pid"] != os.getppid()
        or root == work
        or not work.name.startswith(f"{APP_ID}-backup-{APP_VERSION}-")
        or not is_newer(job["tag"], APP_VERSION)
    ):
        return 1
    parent = _kernel.OpenProcess(0x101000, False, job["pid"])
    if not parent:
        return 1
    guard = None
    resume = False
    stopped = False
    failure = None
    new = {}
    scratch = None
    try:
        if not _parent_matches(parent, root):
            raise ValueError("Unexpected installer parent")
        old = inventory(previous)
        # Stage and roll back on the installation volume even when AppData is on another drive.
        scratch = Path(tempfile.mkdtemp(prefix=".update-", dir=root))
        try:
            new = extract(
                Path(job["archive"]),
                scratch / "stage",
                job["tag"],
                job["checksum"],
                base=old if job["patch"] else None,
            )
        except Exception:
            if job["patch"]:
                (work / "patch-invalid").touch(exist_ok=False)
            raise
        preflight(root, old, new, data)
        if (work / "cancel").exists():
            return 0
        guard = _event(UPDATE_EVENT)
        if ctypes.get_last_error() == 183:
            raise OSError("An update is already running")
        resume = event_exists(_EXITED)
        deadline = time.monotonic() + 20
        while event_exists(_EXITED):
            if time.monotonic() >= deadline:
                raise TimeoutError("Game watcher did not stop")
            time.sleep(0.2)
        if not _wait_commit(work, parent):
            return 0
        stopped = True
        replace_runtime(root, scratch, old, new, lambda: _restart(root, job["args"], job["tag"]))
        # Cleanup is best effort. Never undo a successful restart because pruning failed.
        try:
            (work / "complete").touch(exist_ok=False)
            prune_backups(work, root)
        except Exception as exc:
            _record(work, exc)
    except Exception as exc:
        failure = exc
        _record(work, exc)
        if stopped:
            try:
                if not isinstance(exc, RollbackError):
                    verify(root, old)
                    _restart(root, job["args"], APP_VERSION)
                    with suppress(OSError):
                        (work / "restored").touch(exist_ok=False)
            except Exception as recovery:
                failure = RollbackError(f"{exc}; restart failed: {recovery}")
                _record(work, failure)
    finally:
        _kernel.CloseHandle(parent)
        if guard:
            _kernel.CloseHandle(guard)
        if resume and not isinstance(failure, RollbackError):
            try:
                task = LogonTask().lookup()
                if task and task.Enabled:
                    task.Run(None)
            except Exception as exc:
                _record(work, exc)
        if scratch and not isinstance(failure, RollbackError):
            discard_generated(scratch / "stage", new)
            discard_generated(scratch / "moved", old)
            with suppress(OSError):
                scratch.rmdir()
    if failure and (work / "commit").exists():
        ctypes.windll.user32.MessageBoxW(None, f"{job['failure']}\n{previous}\n\n{failure}", APP_NAME, 0x10)
    return int(failure is not None)
