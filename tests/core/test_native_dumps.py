"""WER policy ownership and native dump export boundaries."""

import json
import os
import struct
import sys
from contextlib import nullcontext
from types import SimpleNamespace
from zipfile import ZipFile

from nightreign_overlay.core import diagnostics, native_dumps


def test_registers_only_the_packaged_app_and_preserves_existing_policy(tmp_path, monkeypatch):
    values = {}
    key_exists = False
    writes = []

    def open_key(root, path, reserved, access):
        assert root == 1
        assert path.endswith(r"LocalDumps\nightreign-overlay-helper.exe")
        if not key_exists:
            raise FileNotFoundError
        return nullcontext(None)

    def create_key(*_args):
        nonlocal key_exists
        key_exists = True
        return nullcontext(None)

    def set_value(key, name, reserved, kind, value):
        writes.append(name)
        values[name] = value, kind

    monkeypatch.setitem(
        sys.modules,
        "winreg",
        SimpleNamespace(
            HKEY_LOCAL_MACHINE=1,
            KEY_WOW64_64KEY=2,
            KEY_READ=4,
            KEY_SET_VALUE=8,
            REG_EXPAND_SZ=2,
            REG_DWORD=4,
            OpenKey=open_key,
            CreateKeyEx=create_key,
            SetValueEx=set_value,
            QueryValueEx=lambda key, name: values[name],
        ),
    )
    directory = tmp_path / "native"
    assert native_dumps.configure_windows_minidumps(directory) == "configured"
    assert directory.is_dir()
    assert values["DumpType"] == (1, 4)
    assert values["DumpCount"] == (5, 4)
    assert values["DumpFolder"][0].startswith("%APPDATA%")
    assert native_dumps.configure_windows_minidumps(directory) == "configured"
    values["DumpType"] = (2, 4)
    assert native_dumps.configure_windows_minidumps(directory) == "existing_policy"
    assert writes == ["DumpFolder", "DumpCount", "DumpType"]
    assert values["DumpType"] == (2, 4)


def _dump():
    header = struct.pack("<4sIIIIQ", b"MDMP", 0xA793, 1, 32, 0, 0) + bytes(4)
    return header + struct.pack("<III", 6, 168, 44) + bytes(168)


def test_native_dumps_respect_explicit_override_and_require_valid_exception_stream(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics, "read_windows_application_errors", lambda: None)
    crashes = tmp_path / "crashes"
    native = crashes / "native"
    native.mkdir(parents=True)
    fname = "nightreign-overlay-helper.exe.123.dmp"
    dump = _dump()
    (native / fname).write_bytes(dump)
    (native / "nightreign-overlay-helper.exe.999.dmp").write_bytes(dump[:-1])
    (native / "other.exe.123.dmp").write_bytes(dump)
    fatal = crashes / "python-fatal-20261215T030000_000000Z-123.log"
    fatal.write_bytes(b"fatal traceback")
    fatal.with_suffix(".json").write_text('{"pid": 123}', encoding="utf-8")
    (crashes / "python-fatal-active.json").write_text("{}", encoding="utf-8")

    for include in (False, True):
        destination = tmp_path / "output.zip"
        diagnostics.create_diagnostic_archive(tmp_path, destination, "", include_native_dumps=include)
        with ZipFile(destination) as archive:
            assert archive.testzip() is None
            assert archive.read(f"crashes/{fatal.with_suffix('.json').name}") == b'{"pid": 123}'
            assert "crashes/python-fatal-active.json" not in archive.namelist()
            dumps = [name for name in archive.namelist() if name.endswith(".dmp")]
            assert dumps == ([f"crashes/native/{fname}"] if include else [])
            summary = json.loads(archive.read("manifest.json"))["native_dumps"]
            assert summary["requested"] is include
            assert summary["eligible"] == [fname]
            assert summary["included"] == dumps
            assert summary["excluded"] == {"invalid_or_incomplete": 1}
            if include:
                assert archive.read(dumps[0]) == dump


def test_export_newest_three_and_record_limits_and_missing_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics, "read_windows_application_errors", lambda: None)
    native = tmp_path / "crashes" / "native"
    assert native_dumps.scan_native_dumps(native).status == "missing"
    native.mkdir(parents=True)
    paths = []
    for index, pid in enumerate((500, 400, 300, 200, 100)):
        path = native / f"nightreign-overlay-helper.exe.{pid}.dmp"
        path.write_bytes(_dump())
        os.utime(path, (1700000000 + index, 1700000000 + index))
        paths.append(path)
    monkeypatch.setattr(native_dumps, "_EXTRA_DUMPS_BUDGET", 2 * len(_dump()))
    result = diagnostics.create_diagnostic_archive(tmp_path, tmp_path / "report.zip", "")
    with ZipFile(result.path) as archive:
        summary = json.loads(archive.read("manifest.json"))["native_dumps"]
        assert summary["excluded"] == {"extra_files_budget": 2}
        assert summary["included"] == [f"crashes/native/{path.name}" for path in reversed(paths[-3:])]
        assert summary["included"] == [name for name in archive.namelist() if name.endswith(".dmp")]
    monkeypatch.setattr(native_dumps, "_EXTRA_DUMPS_BUDGET", 4 * len(_dump()))
    assert list(native_dumps.scan_native_dumps(native).selected) == list(reversed(paths[-4:]))
    monkeypatch.setattr(native_dumps, "_MAX_EXPORT_BYTES", 2 * len(_dump()))
    scan = native_dumps.scan_native_dumps(native)
    assert list(scan.selected) == [paths[4], paths[3]]
    assert scan.excluded == {"size_limit": 3}


def test_dump_replaced_or_removed_after_scan_is_reported(tmp_path, monkeypatch):
    native = tmp_path / "crashes" / "native"
    native.mkdir(parents=True)
    changed, removed = [native / f"nightreign-overlay-helper.exe.{pid}.dmp" for pid in (7, 8)]
    changed.write_bytes(_dump())
    removed.write_bytes(_dump())

    def change_after_scan():
        changed.write_bytes(b"incomplete replacement")
        removed.unlink()

    monkeypatch.setattr(diagnostics, "read_windows_application_errors", change_after_scan)
    result = diagnostics.create_diagnostic_archive(
        tmp_path, tmp_path / "archive.zip", "report", include_native_dumps=True
    )
    with ZipFile(result.path) as archive:
        summary = json.loads(archive.read("manifest.json"))["native_dumps"]
        assert summary["skipped"] == {changed.name: "changed", removed.name: "disappeared"}
        assert summary["included"] == []
        assert len(result.skipped) == 2
        assert archive.read("problem.txt") == b"report"
