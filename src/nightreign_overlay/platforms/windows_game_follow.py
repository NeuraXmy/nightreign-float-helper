"""Current-user Windows logon task and game process monitoring."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from ctypes import wintypes as wt
from pathlib import Path

from nightreign_overlay.core.log import get_logger
from nightreign_overlay.core.paths import DATA_DIR_ENV
from nightreign_overlay.meta import APP_ID

log = get_logger(__name__)
POLL_SECONDS = 5
COOLDOWN_SECONDS = 60
UPDATE_EVENT = f"Local\\{APP_ID}-installing"
_RUNNING = f"Local\\{APP_ID}-running"
_EXITED = f"Local\\{APP_ID}-exited"


class _ProcessInfo(ctypes.Structure):
    _fields_ = [("session", wt.DWORD), ("pid", wt.DWORD), ("name", wt.LPWSTR), ("sid", wt.LPVOID)]


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel.ProcessIdToSessionId.argtypes = [wt.DWORD, ctypes.POINTER(wt.DWORD)]
_kernel.CreateEventW.argtypes = [wt.LPVOID, wt.BOOL, wt.BOOL, wt.LPCWSTR]
_kernel.CreateEventW.restype = wt.HANDLE
_kernel.OpenEventW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
_kernel.OpenEventW.restype = wt.HANDLE
_kernel.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
_kernel.SetEvent.argtypes = [wt.HANDLE]
_kernel.CloseHandle.argtypes = [wt.HANDLE]
_wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
_wts.WTSEnumerateProcessesW.argtypes = [
    wt.HANDLE,
    wt.DWORD,
    wt.DWORD,
    ctypes.POINTER(ctypes.POINTER(_ProcessInfo)),
    ctypes.POINTER(wt.DWORD),
]
_wts.WTSFreeMemory.argtypes = [wt.LPVOID]
_wts.WTSFreeMemory.restype = None


def _matches_game(entries: list[_ProcessInfo], session: int) -> bool:
    return any(
        entry.session == session and (entry.name or "").casefold() == "nightreign.exe" for entry in entries
    )


def game_running() -> bool:
    session = wt.DWORD()
    count = wt.DWORD()
    entries = ctypes.POINTER(_ProcessInfo)()
    if not _kernel.ProcessIdToSessionId(os.getpid(), ctypes.byref(session)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not _wts.WTSEnumerateProcessesW(None, 0, 1, ctypes.byref(entries), ctypes.byref(count)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return _matches_game(entries[: count.value], session.value)
    finally:
        _wts.WTSFreeMemory(entries)


def command(mode: str) -> list[str]:
    if getattr(sys, "frozen", False):
        args = [sys.executable]
    else:
        python = Path(sys.executable).with_name("pythonw.exe")
        source = Path(__file__).resolve().parents[2]
        main = source.parent / "main.py"
        args = [
            str(python),
            *([str(main)] if source.name == "src" and main.is_file() else ["-m", "nightreign_overlay"]),
        ]
    args.append(mode)
    if override := os.environ.get(DATA_DIR_ENV):
        args.extend(["--data-dir", os.path.abspath(override)])
    return args


class LogonTask:
    def __init__(self):
        from comtypes.client import CreateObject

        self.service = CreateObject("Schedule.Service", dynamic=True)
        self.service.Connect()
        self.folder = self.service.GetFolder("\\")
        self.user = f"{self.service.ConnectedDomain}\\{self.service.ConnectedUser}"
        self.name = f"{APP_ID}-watch-{self.service.ConnectedDomain}-{self.service.ConnectedUser}"

    def lookup(self):
        from comtypes import COMError

        try:
            return self.folder.GetTask(self.name)
        except COMError:
            # Late-bound COM can report only DISP_E_EXCEPTION for a missing task.
            if any(task.Name == self.name for task in self.folder.GetTasks(0)):
                raise
            return None

    def enabled(self) -> bool:
        task = self.lookup()
        return bool(task and task.Enabled)

    def configure(self, enabled: bool) -> None:
        if not enabled:
            if self.lookup():
                # The watcher exits on its next poll. Stopping the task could kill the GUI child.
                self.folder.DeleteTask(self.name, 0)
                log.info("Game watcher task removed")
            return
        definition = self.service.NewTask(0)
        definition.Principal.UserId = self.user
        definition.Principal.LogonType = 3  # TASK_LOGON_INTERACTIVE_TOKEN
        definition.Principal.RunLevel = 1  # Match the GUI's administrator manifest.
        trigger = definition.Triggers.Create(9)  # TASK_TRIGGER_LOGON
        trigger.UserId = self.user
        settings = definition.Settings
        settings.ExecutionTimeLimit = "PT0S"
        settings.DisallowStartIfOnBatteries = False
        settings.StopIfGoingOnBatteries = False
        settings.MultipleInstances = 2  # TASK_INSTANCES_IGNORE_NEW
        program, *args = command("--watch-game")
        action = definition.Actions.Create(0)
        action.Path = program
        action.Arguments = subprocess.list2cmdline(args)
        action.WorkingDirectory = str(Path(program).parent)
        task = self.folder.RegisterTaskDefinition(self.name, definition, 6, self.user, None, 3)
        try:
            task.Run(None)
            log.info("Game watcher task registered and started")
        except Exception:
            try:
                self.folder.DeleteTask(self.name, 0)
            except Exception:
                log.exception("Cannot remove game watcher task after startup failure")
            raise


def _event(name: str) -> int:
    handle = _kernel.CreateEventW(None, False, False, name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


class Presence:
    """Hold a session-local handle for the GUI lifetime, even for a manual launch."""

    def __init__(self):
        self.handle = _event(_RUNNING)

    def close(self):
        exited = _kernel.OpenEventW(2, False, _EXITED)  # EVENT_MODIFY_STATE
        if exited:
            _kernel.SetEvent(exited)
            _kernel.CloseHandle(exited)
        _kernel.CloseHandle(self.handle)


def event_exists(name: str) -> bool:
    handle = _kernel.OpenEventW(0x100000, False, name)  # SYNCHRONIZE
    if handle:
        _kernel.CloseHandle(handle)
        return True
    if ctypes.get_last_error() != 2:  # ERROR_FILE_NOT_FOUND
        raise ctypes.WinError(ctypes.get_last_error())
    return False


def helper_running() -> bool:
    return event_exists(_RUNNING)


def watch_game() -> int:
    # The exit event also guards against a second watcher after a quick off/on.
    exited = _event(_EXITED)
    try:
        if ctypes.get_last_error() != 183:  # ERROR_ALREADY_EXISTS
            log.info("Game watcher started (poll=%ds cooldown=%ds)", POLL_SECONDS, COOLDOWN_SECONDS)
            _watch_loop(exited)
        else:
            log.info("Another watcher is already running")
    finally:
        _kernel.CloseHandle(exited)
    return 0


def _watch_loop(exited: int) -> None:
    task = None
    failures = 0
    deadline = 0.0
    was_running = False
    child = None
    while True:
        try:
            if event_exists(UPDATE_EVENT):
                log.info("Stopping watcher for update")
                return
            if task is None:
                task = LogonTask()
            if not task.enabled():
                log.info("Watcher task disabled or removed")
                return
            running = helper_running()
            if child is not None:
                if running:
                    child = None
                elif (code := child.poll()) is not None:
                    if code:
                        log.error("Auto-launched helper exited before being detected (exit=%d)", code)
                    child = None
            signal = _kernel.WaitForSingleObject(exited, 0)
            if signal == -1:
                raise ctypes.WinError(ctypes.get_last_error())
            if signal == 0 or (was_running and not running):
                log.info("Helper closed; pausing automatic launch for %ds", COOLDOWN_SECONDS)
                deadline = time.monotonic() + COOLDOWN_SECONDS
            was_running = running
            if not running and child is None and time.monotonic() >= deadline and game_running():
                deadline = time.monotonic() + COOLDOWN_SECONDS
                log.info("Game detected; starting helper")
                child = subprocess.Popen(
                    command("--game-launched"), env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
                )
            if failures:
                log.info("Game watcher recovered after %d failed polls", failures)
                failures = 0
        except Exception:
            # Task Scheduler can be unavailable at login or invalidate an existing COM proxy.
            task = None
            failures += 1
            if failures == 1 or failures % 12 == 0:
                log.exception("Game watcher poll failed (%d); retrying in %ds", failures, POLL_SECONDS)
        time.sleep(POLL_SECONDS)
