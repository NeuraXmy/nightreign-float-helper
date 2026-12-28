"""Read-only module and file version queries for Windows diagnostics."""

from __future__ import annotations

import ctypes
import struct
from ctypes import wintypes
from functools import lru_cache


def loaded_modules() -> list[str]:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    enumerate_modules = kernel.K32EnumProcessModules
    enumerate_modules.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.HMODULE),
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    enumerate_modules.restype = wintypes.BOOL
    filename = kernel.GetModuleFileNameW
    filename.argtypes = [wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
    filename.restype = wintypes.DWORD
    process = kernel.GetCurrentProcess()
    needed = wintypes.DWORD()
    handles = (wintypes.HMODULE * 512)()
    for _ in range(3):
        if not enumerate_modules(process, handles, ctypes.sizeof(handles), ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        count = needed.value // ctypes.sizeof(wintypes.HMODULE)
        if count <= len(handles):
            break
        handles = (wintypes.HMODULE * (count + 64))()
    else:
        raise OSError("Module list changed during enumeration")
    buffer = ctypes.create_unicode_buffer(32768)
    paths = []
    for handle in handles[:count]:
        length = filename(handle, buffer, len(buffer))
        if 0 < length < len(buffer):
            paths.append(buffer.value)
    return paths


@lru_cache(maxsize=32)
def file_version(path: str) -> str | None:
    """Read VS_FIXEDFILEINFO without loading the target executable or DLL."""
    try:
        version = ctypes.WinDLL("version", use_last_error=True)
        size_of = version.GetFileVersionInfoSizeW
        size_of.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        size_of.restype = wintypes.DWORD
        read = version.GetFileVersionInfoW
        read.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID]
        read.restype = wintypes.BOOL
        query = version.VerQueryValueW
        query.argtypes = [
            wintypes.LPCVOID,
            wintypes.LPCWSTR,
            ctypes.POINTER(wintypes.LPVOID),
            ctypes.POINTER(wintypes.UINT),
        ]
        query.restype = wintypes.BOOL
        size = size_of(path, None)
        if not 0 < size <= 1024 * 1024:
            return None
        data = ctypes.create_string_buffer(size)
        if not read(path, 0, size, data):
            return None
        pointer = wintypes.LPVOID()
        length = wintypes.UINT()
        if not query(data, "\\", ctypes.byref(pointer), ctypes.byref(length)):
            return None
        if not pointer.value or length.value < 16:
            return None
        signature, _, high, low = struct.unpack("<4I", ctypes.string_at(pointer, 16))
        if signature == 0xFEEF04BD:
            return f"{high >> 16}.{high & 0xFFFF}.{low >> 16}.{low & 0xFFFF}"
    except (AttributeError, OSError):
        return None
    return None
