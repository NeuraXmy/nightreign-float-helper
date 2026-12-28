"""Start a child with the interactive Windows shell's token and capture its output."""

import _winapi
import ctypes
import os
import subprocess
from contextlib import suppress
from ctypes import wintypes as w

from nightreign_overlay.platforms.windows_processes import window_pid


class _StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", w.DWORD),
        ("reserved", w.LPWSTR),
        ("desktop", w.LPWSTR),
        ("title", w.LPWSTR),
        ("x", w.DWORD),
        ("y", w.DWORD),
        ("width", w.DWORD),
        ("height", w.DWORD),
        ("columns", w.DWORD),
        ("rows", w.DWORD),
        ("fill", w.DWORD),
        ("flags", w.DWORD),
        ("show", w.WORD),
        ("reserved_size", w.WORD),
        ("reserved_data", w.LPVOID),
        ("stdin", w.HANDLE),
        ("stdout", w.HANDLE),
        ("stderr", w.HANDLE),
    ]


class _ProcessInfo(ctypes.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


_TOKEN_ASSIGN_PRIMARY = 0x0001
_TOKEN_DUPLICATE = 0x0002
_TOKEN_QUERY = 0x0008
_TOKEN_ADJUST_DEFAULT = 0x0080
_TOKEN_ADJUST_SESSIONID = 0x0100


def _windows_error(operation: str) -> OSError:
    code = ctypes.get_last_error()
    return ctypes.WinError(code, f"{operation}: {ctypes.FormatError(code).strip()}")


def _launch(executable: str, args: list[str], startup: _StartupInfo) -> tuple[int, int]:
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetShellWindow.argtypes = []
    user.GetShellWindow.restype = w.HWND
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    security.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
    security.OpenProcessToken.restype = w.BOOL
    security.GetTokenInformation.argtypes = [
        w.HANDLE,
        ctypes.c_int,
        w.LPVOID,
        w.DWORD,
        ctypes.POINTER(w.DWORD),
    ]
    security.GetTokenInformation.restype = w.BOOL
    security.DuplicateTokenEx.argtypes = [
        w.HANDLE,
        w.DWORD,
        w.LPVOID,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(w.HANDLE),
    ]
    security.DuplicateTokenEx.restype = w.BOOL
    security.CreateProcessWithTokenW.argtypes = [
        w.HANDLE,
        w.DWORD,
        w.LPCWSTR,
        w.LPWSTR,
        w.DWORD,
        w.LPVOID,
        w.LPCWSTR,
        ctypes.POINTER(_StartupInfo),
        ctypes.POINTER(_ProcessInfo),
    ]
    security.CreateProcessWithTokenW.restype = w.BOOL

    hwnd = user.GetShellWindow()
    pid = window_pid(hwnd) if hwnd else 0
    if not pid:
        raise OSError("No interactive Windows shell is available")
    shell = _winapi.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    token = w.HANDLE()
    primary_token = w.HANDLE()
    size = w.DWORD()
    info = _ProcessInfo()
    try:
        if not security.OpenProcessToken(shell, _TOKEN_QUERY | _TOKEN_DUPLICATE, ctypes.byref(token)):
            raise _windows_error("OpenProcessToken(shell)")
        elevated = w.DWORD()
        if not security.GetTokenInformation(
            token, 20, ctypes.byref(elevated), ctypes.sizeof(elevated), ctypes.byref(size)
        ):  # TokenElevation
            raise _windows_error("GetTokenInformation(TokenElevation)")
        if elevated.value:
            raise OSError("The interactive Windows shell is elevated")

        # Secondary Logon needs to adjust its copy's defaults and session when creating the process.
        access = (
            _TOKEN_QUERY
            | _TOKEN_DUPLICATE
            | _TOKEN_ASSIGN_PRIMARY
            | _TOKEN_ADJUST_DEFAULT
            | _TOKEN_ADJUST_SESSIONID
        )
        if not security.DuplicateTokenEx(token, access, None, 2, 1, ctypes.byref(primary_token)):
            # SecurityImpersonation, TokenPrimary
            raise _windows_error("DuplicateTokenEx(shell)")

        cmdline = ctypes.create_unicode_buffer(subprocess.list2cmdline([executable, *args]))
        # Use the desktop user's environment, without the overlay's DPI shim.
        if not security.CreateProcessWithTokenW(
            primary_token,
            0,
            executable,
            cmdline,
            _winapi.CREATE_NO_WINDOW,
            None,
            os.path.dirname(executable),
            ctypes.byref(startup),
            ctypes.byref(info),
        ):
            raise _windows_error("CreateProcessWithTokenW")
    finally:
        if primary_token.value:
            _winapi.CloseHandle(primary_token.value)
        if token.value:
            _winapi.CloseHandle(token.value)
        _winapi.CloseHandle(shell)
    _winapi.CloseHandle(info.thread)
    return info.process, info.pid


class UnelevatedProcess:
    def __init__(self, executable: str, args: list[str]):
        from msvcrt import get_osfhandle

        self._process = None
        self._pipes = []
        writers = []
        try:
            for _ in range(2):
                reader, writer = _winapi.CreatePipe(None, 0)
                self._pipes.append(reader)
                writers.append(writer)
                os.set_handle_inheritable(writer, True)
            with open(os.devnull, "rb") as stdin:
                input_handle = get_osfhandle(stdin.fileno())
                os.set_handle_inheritable(input_handle, True)
                startup = _StartupInfo(
                    cb=ctypes.sizeof(_StartupInfo),
                    flags=_winapi.STARTF_USESTDHANDLES | _winapi.STARTF_USESHOWWINDOW,
                    show=_winapi.SW_HIDE,
                    stdin=input_handle,
                    stdout=writers[0],
                    stderr=writers[1],
                )
                self._process, self.pid = _launch(executable, args, startup)
        except BaseException:
            self.close()
            raise
        finally:
            for writer in writers:
                _winapi.CloseHandle(writer)

    def read(self, stream: int, limit: int) -> bytes:
        handle = self._pipes[stream]
        try:
            available, _ = _winapi.PeekNamedPipe(handle, 0)
            if available and limit:
                data, _ = _winapi.ReadFile(handle, min(limit, available))
                return data
        except OSError as error:
            if error.winerror not in (_winapi.ERROR_BROKEN_PIPE, _winapi.ERROR_NO_DATA):
                raise
        return b""

    def poll(self) -> int | None:
        if _winapi.WaitForSingleObject(self._process, 0) == _winapi.WAIT_OBJECT_0:
            return _winapi.GetExitCodeProcess(self._process)
        return None

    def kill(self) -> None:
        try:
            _winapi.TerminateProcess(self._process, 1)
        except OSError:
            if self.poll() is None:
                raise

    def close(self) -> None:
        if self._process is not None:
            with suppress(OSError):
                if self.poll() is None:
                    self.kill()
            _winapi.CloseHandle(self._process)
            self._process = None
        for handle in self._pipes:
            _winapi.CloseHandle(handle)
        self._pipes.clear()
