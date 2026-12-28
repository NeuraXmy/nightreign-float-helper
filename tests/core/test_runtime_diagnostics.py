"""Bounded diagnostic events and Windows image evidence."""

import json
import logging
import ntpath
import os
import sys
from zipfile import ZipFile

import pytest

from nightreign_overlay.core import diagnostics
from nightreign_overlay.core import runtime_diagnostics as runtime
from nightreign_overlay.platforms import windows_modules, windows_processes


@pytest.fixture
def events(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    logger = logging.Logger("test.events")
    monkeypatch.setattr(runtime, "_logger", logger)
    monkeypatch.setattr(runtime, "_snapshots", set())
    runtime.setup_events(logs)
    try:
        yield logs / "diagnostics.jsonl"
    finally:
        for handler in logger.handlers:
            handler.close()


def test_bounded_events_are_in_archive_and_not_in_app_log(events, monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(diagnostics, "read_windows_application_errors", lambda: None)
    handler = runtime._logger.handlers[0]
    assert handler.maxBytes == 512 * 1024
    handler.maxBytes = 240
    with caplog.at_level("INFO"):
        for number in range(20):
            runtime.event("playtime_start", request=number)
    assert "playtime_start" not in caplog.text
    assert len(list(events.parent.glob("diagnostics.jsonl*"))) == 3
    report = diagnostics.create_diagnostic_archive(tmp_path, tmp_path / "events.zip", "")
    with ZipFile(report.path) as archive:
        assert "logs/diagnostics.jsonl.2" in archive.namelist()
        last = json.loads(archive.read("logs/diagnostics.jsonl").splitlines()[-1])
        assert last["request"] == 19 and last["pid"] == os.getpid()
        assert last["utc"].endswith("+00:00")


def test_tls_snapshot_preserves_duplicates_and_limits_probes(events, monkeypatch):
    paths = [
        r"C:\Users\alice\app\_internal\libcrypto-3-x64.dll",
        r"C:\Program Files\MySQL\bin\libcrypto-3-x64.dll",
        r"D:\alice\private\libssl-3-x64.dll",
        r"C:\Users\alice\unrelated.dll",
    ]
    monkeypatch.setattr(runtime.sys, "platform", "win32")
    monkeypatch.setattr(runtime.sys, "executable", r"C:\Users\alice\app\helper.exe")
    monkeypatch.setenv("PROGRAMW6432", r"C:\Program Files")
    monkeypatch.setattr(windows_modules, "loaded_modules", lambda: paths)
    monkeypatch.setattr(windows_modules, "file_version", lambda path: "3.0.9" if "MySQL" in path else "3.5.9")
    runtime.snapshot_tls("after_get")
    runtime.snapshot_tls("after_get")
    text = events.read_text(encoding="utf-8")
    assert "alice" not in text and "unrelated" not in text
    modules = json.loads(text)["modules"]
    assert [module["origin"] for module in modules] == [
        "app/_internal/libcrypto-3-x64.dll",
        "program_files/MySQL/bin/libcrypto-3-x64.dll",
        "external",
    ]
    assert [module["version"] for module in modules] == ["3.5.9", "3.0.9", "3.5.9"]

    def failed():
        raise OSError("private path")

    monkeypatch.setattr(windows_modules, "loaded_modules", failed)
    runtime.snapshot_tls("first_reply")
    last = events.read_text(encoding="utf-8").splitlines()[-1]
    assert json.loads(last)["error"] == "OSError" and "private" not in last


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 process and version APIs")
def test_windows_module_versions_and_current_process_elevation():
    modules = windows_modules.loaded_modules()
    kernel = next(path for path in modules if ntpath.basename(path).lower() == "kernel32.dll")
    version = windows_modules.file_version(kernel)
    assert version and len(version.split(".")) == 4
    assert isinstance(windows_processes.process_elevated(os.getpid()), bool)
    assert windows_processes.process_elevated(0) is None


def test_private_helper_stream_is_summarized_and_rate_limited(events, monkeypatch):
    now = [10.0]
    monkeypatch.setattr(runtime, "time", type("Clock", (), {"monotonic": lambda: now[0]}))
    for _ in range(101):
        runtime.helper_error("helper", b"private-path System.IO.IOException 0x80070005 private-id")
    now[0] += 30
    runtime.helper_error("helper", b"private-id")
    runtime.event("bad_data", invalid=float("nan"))
    data = events.read_text()
    assert "private" not in data
    first, second = map(json.loads, data.splitlines())
    assert first["exceptions"] == ["System.IO.IOException"]
    assert first["codes"] == ["0x80070005"]
    assert second["suppressed"] == 100


def test_event_bus_preserves_failure_counts_without_logging_payload(events, qapp, caplog):
    from nightreign_overlay.core.events import EventBus

    bus = EventBus()
    delivered = []

    def subscriber(value):
        if value:
            raise RuntimeError("bad state")

    bus.subscribe(str, subscriber)
    bus.subscribe(str, delivered.append)
    with caplog.at_level("INFO"):
        for _ in range(50):
            bus.publish("private-payload")
        bus.publish("")
    assert len(delivered) == 51
    assert sum(record.exc_info is not None for record in caplog.records) == 1
    data = events.read_text()
    assert "private-payload" not in data + caplog.text
    failed, recovered = map(json.loads, data.splitlines())
    assert failed["error"] == "RuntimeError"
    assert recovered["attempts"] == 50
