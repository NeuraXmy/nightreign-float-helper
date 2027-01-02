"""About entry and the real background export dialog's success/retry flow."""

from __future__ import annotations

import json
import os
import struct
import threading
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
import yaml
from PIL import Image
from PyQt6.QtCore import QElapsedTimer, QThread
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QWidget
from qfluentwidgets import PushSettingCard

from nightreign_overlay.core import diagnostics
from nightreign_overlay.core.app_config import AppConfig
from nightreign_overlay.core.config import ConfigStore
from nightreign_overlay.ui.components import diagnostic_export
from nightreign_overlay.ui.pages import about, settings
from tests.support.qt import delete_qobjects


@pytest.fixture(autouse=True)
def _no_real_windows_events(monkeypatch):
    monkeypatch.setattr(diagnostics, "read_windows_application_errors", lambda: None)


def _wait_for_export(qapp, dialog):
    # An immediate validation failure can emit before a QSignalSpy is connected.
    # Wait for the GUI to process completion instead of relying on worker speed.
    deadline = QElapsedTimer()
    deadline.start()
    while dialog._task is not None and deadline.elapsed() < 5000:
        qapp.processEvents()
        QTest.qWait(5)
    assert dialog._task is None


def test_dialog_exports_off_the_gui_thread_and_prevents_duplicate_submissions(qapp, tmp_path, monkeypatch):
    parent = QWidget()
    parent.resize(900, 800)
    parent.show()
    path = tmp_path / "settings.yaml"
    path.write_text("app:\n  language: zh_CN\n  private_note: omitted\nunknown: omitted\n", encoding="utf-8")
    capture_log = tmp_path / "capture-tests" / "test-run" / "native.log"
    capture_log.parent.mkdir(parents=True)
    capture_log.write_bytes(b"Capture probe diagnostic output\n")
    store = ConfigStore(path, parent)
    config = store.bind(AppConfig, "app")
    dialog = diagnostic_export.DiagnosticExportDialog(parent, data_directory=tmp_path, store=store)
    config.master_volume.set(64)  # Still pending on the debounce timer.
    dialog.descriptionEdit.setPlainText("测试描述")
    original_export = diagnostic_export.create_diagnostic_archive
    started, release = threading.Event(), threading.Event()
    worker_threads = []
    snapshot_threads = []
    runtime = {"plugins": {"sample": {"active": True}}}

    def runtime_snapshot():
        snapshot_threads.append(QThread.currentThread())
        return runtime

    dialog.runtime_snapshot = runtime_snapshot

    def export(*args, **kwargs):
        worker_threads.append(QThread.currentThread())
        started.set()
        assert release.wait(5), "Test did not release the worker"
        return original_export(*args, **kwargs)

    monkeypatch.setattr(diagnostic_export, "create_diagnostic_archive", export)
    dialog.show()
    qapp.processEvents()
    try:
        dialog.yesButton.click()
        task = dialog._task
        spy = QSignalSpy(task.signals.finished)
        assert started.wait(2)
        assert snapshot_threads == [qapp.thread()]
        runtime["plugins"]["sample"]["active"] = False
        assert "master_volume" not in path.read_text(encoding="utf-8")
        config.master_volume.set(32)  # A setting changed after clicking export must not leak in.
        assert worker_threads[0] != qapp.thread()
        assert not dialog.yesButton.isEnabled()
        assert not dialog.cancelButton.isEnabled()
        assert dialog.descriptionEdit.isReadOnly()
        assert dialog.validate() is False
        assert dialog._task is task
        dialog.reject()
        assert dialog.isVisible()
    finally:
        release.set()
    assert spy.wait(5000)
    qapp.processEvents()
    assert dialog._task is None
    assert dialog._result.path.is_file()
    assert dialog.yesButton.isEnabled()
    assert dialog.cancelButton.isEnabled()
    with ZipFile(dialog._result.path) as archive:
        assert json.loads(archive.read("runtime.json"))["plugins"]["sample"]["active"]
        assert archive.read("problem.txt").decode("utf-8") == "测试描述"
        assert archive.read(capture_log.relative_to(tmp_path).as_posix()) == capture_log.read_bytes()
        snapshot = yaml.safe_load(archive.read("settings.yaml"))
        assert set(snapshot) == {"app"}
        assert snapshot["app"]["language"] == "zh_CN"
        assert snapshot["app"]["theme"] == config.theme.default
        assert snapshot["app"]["master_volume"] == 64
        assert "private_note" not in snapshot["app"]
    opened = []
    monkeypatch.setattr(diagnostic_export.QDesktopServices, "openUrl", lambda url: opened.append(url))
    dialog.yesButton.click()
    assert Path(opened[0].toLocalFile()) == dialog._result.path.parent
    assert len(list((tmp_path / "reports").glob("*.zip"))) == 1
    delete_qobjects(dialog, parent)


def test_attachment_dedup_removal_and_failed_export_can_be_retried(qapp, tmp_path, monkeypatch):
    parent = QWidget()
    parent.resize(900, 800)
    dialog = diagnostic_export.DiagnosticExportDialog(parent, data_directory=tmp_path)
    first, second = tmp_path / "one.png", tmp_path / "two.png"
    for path in (first, second):
        Image.new("RGB", (4, 4)).save(path)
    monkeypatch.setattr(
        diagnostic_export.QFileDialog,
        "getOpenFileNames",
        lambda *args: ([str(first), str(first), str(second)], ""),
    )
    dialog.addButton.click()
    assert dialog.attachmentList.count() == 2
    dialog.attachmentList.item(1).setSelected(True)
    dialog.removeButton.click()
    assert dialog._attachments == [first]
    first.unlink()
    dialog.yesButton.click()
    _wait_for_export(qapp, dialog)
    assert dialog._result is None
    assert dialog._task is None
    assert dialog.yesButton.isEnabled()
    assert dialog.addButton.isEnabled()
    assert not dialog.descriptionEdit.isReadOnly()
    assert dialog.statusLabel.text()
    dialog.attachmentList.item(0).setSelected(True)
    dialog.removeButton.click()
    dialog.yesButton.click()
    _wait_for_export(qapp, dialog)
    assert dialog._result.path.exists()
    delete_qobjects(dialog, parent)


def test_only_about_button_opens_export_dialog(store, qapp, monkeypatch):
    opened = []

    class Dialog:
        def __init__(self, parent, *, store):
            opened.extend((parent, store))

        def exec(self):
            opened.append("exec")

        def deleteLater(self):
            opened.append("delete")

    monkeypatch.setattr(about, "DiagnosticExportDialog", Dialog)
    settings_page = settings.SettingsPage(
        store.bind(AppConfig, "app"), SimpleNamespace(records=lambda: [], config_store=store)
    )
    assert not hasattr(settings_page, "diagnosticExportCard")
    page = about.AboutPage(store.bind(AppConfig, "app"), store=store)
    page.findChild(PushSettingCard).clicked.emit()
    assert opened == [page.window(), store, "exec", "delete"]
    delete_qobjects(page, settings_page)


def test_export_automatically_includes_up_to_five_small_dumps(qapp, tmp_path):
    parent = QWidget()
    dialog = diagnostic_export.DiagnosticExportDialog(parent, data_directory=tmp_path)
    assert not hasattr(dialog, "includeDumps")
    native = tmp_path / "crashes" / "native"
    native.mkdir(parents=True)
    header = struct.pack("<4sIIIIQ", b"MDMP", 0xA793, 1, 32, 0, 0) + bytes(4)
    dump = header + struct.pack("<III", 6, 168, 44) + bytes(168)
    for pid in range(1, 7):
        path = native / f"nightreign-overlay-helper.exe.{pid}.dmp"
        path.write_bytes(dump)
        os.utime(path, (1700000000 + pid, 1700000000 + pid))
    dialog.yesButton.click()
    _wait_for_export(qapp, dialog)
    with ZipFile(dialog._result.path) as archive:
        assert [name for name in archive.namelist() if name.endswith(".dmp")] == [
            f"crashes/native/nightreign-overlay-helper.exe.{pid}.dmp" for pid in range(6, 1, -1)
        ]
    delete_qobjects(dialog, parent)


def test_snapshot_exceptions_do_not_block_feedback(qapp, tmp_path, monkeypatch, store):
    def broken(*args, **kwargs):
        raise RuntimeError("private context")

    parent = QWidget()
    dialog = diagnostic_export.DiagnosticExportDialog(parent, data_directory=tmp_path, store=store)
    monkeypatch.setattr(store, "snapshot", broken)
    dialog.runtime_snapshot = broken
    dialog.descriptionEdit.setPlainText("survives")
    dialog.yesButton.click()
    _wait_for_export(qapp, dialog)
    with ZipFile(dialog._result.path) as archive:
        assert json.loads(archive.read("runtime.json")) == {
            "snapshot_error": "RuntimeError",
            "settings_snapshot_error": "RuntimeError",
        }
        assert archive.read("problem.txt") == b"survives"
    delete_qobjects(dialog, parent)
