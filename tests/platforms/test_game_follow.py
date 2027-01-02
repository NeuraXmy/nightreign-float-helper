"""Windows task integration without registering a real logon task or launching the GUI."""

import sys
from types import SimpleNamespace
from unittest.mock import Mock, call
from uuid import uuid4

import pytest

from nightreign_overlay.app import Application
from nightreign_overlay.core.app_config import AppConfig
from nightreign_overlay.core.events import EventBus
from nightreign_overlay.core.i18n import Translator
from nightreign_overlay.core.services import ServiceRegistry
from nightreign_overlay.plugin import PluginManager
from nightreign_overlay.ui.components import ConfigSwitchCard
from nightreign_overlay.ui.pages import settings
from tests.support.qt import delete_qobjects

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows logon task")


@pytest.fixture
def follow(monkeypatch):
    from nightreign_overlay.platforms import windows_game_follow as module

    key = str(uuid4())
    monkeypatch.setattr(module, "APP_ID", key)
    monkeypatch.setattr(module, "_RUNNING", key + "-running")
    monkeypatch.setattr(module, "_EXITED", key + "-exited")
    return module


def test_process_matches_session_and_exact_image(follow):
    assert isinstance(follow.game_running(), bool)
    entries = (follow._ProcessInfo * 3)(
        (1, 7, "nightreign.exe", None), (2, 8, "other-nightreign.exe", None), (2, 9, "Nightreign.EXE", None)
    )

    assert follow._matches_game(entries[:], 2)
    entries[2].name = None
    assert not follow._matches_game(entries[:], 2)


def test_source_and_frozen_launch_arguments(follow, monkeypatch, tmp_path):
    monkeypatch.delenv(follow.DATA_DIR_ENV, raising=False)
    source = follow.command("--watch-game")
    assert source[0].endswith("pythonw.exe")
    assert source[1].endswith("main.py")
    assert source[-1] == "--watch-game"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv(follow.DATA_DIR_ENV, str(tmp_path))
    assert follow.command("--game-launched") == [
        sys.executable,
        "--game-launched",
        "--data-dir",
        str(tmp_path),
    ]


def test_logon_definition_and_cleanup(follow, monkeypatch, tmp_path):
    task = follow.LogonTask()
    task.folder = Mock()
    monkeypatch.setenv(follow.DATA_DIR_ENV, str(tmp_path / "data dir"))
    task.configure(True)
    register = task.folder.RegisterTaskDefinition
    definition = register.call_args.args[1]
    assert definition.Triggers.Item(1).UserId == task.user
    assert definition.Triggers.Item(1).Type == 9
    assert definition.Principal.RunLevel == 1
    assert definition.Settings.ExecutionTimeLimit == "PT0S"
    assert "--watch-game" in definition.Actions.Item(1).Arguments
    assert str(tmp_path / "data dir") in definition.Actions.Item(1).Arguments
    register.return_value.Run.assert_called_once_with(None)
    task.configure(False)
    task.folder.DeleteTask.assert_called_once_with(task.name, 0)
    register.return_value.Run.side_effect = OSError()
    with pytest.raises(OSError):
        task.configure(True)
    assert task.folder.DeleteTask.call_count == 2


def test_watcher_cooldown_and_manual_presence(follow, monkeypatch):
    now = 0
    launches = []
    manual = follow.Presence()

    def sleep(seconds):
        nonlocal now
        assert seconds == 5
        now += seconds
        if now == 10:
            manual.close()
        if now == 75:
            # Even a complete manual open/close between two polls resets the buffer.
            follow.Presence().close()

    monkeypatch.setattr(follow, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(follow, "LogonTask", lambda: SimpleNamespace(enabled=lambda: now < 150))
    monkeypatch.setattr(follow, "game_running", lambda: True)
    monkeypatch.setattr(follow.subprocess, "Popen", lambda cmd, **kw: launches.append((now, cmd)))
    assert follow.watch_game() == 0
    assert launches == [(t, follow.command("--game-launched")) for t in (70, 135)]


def test_auto_exit_only_after_buffer_with_task_enabled(follow, monkeypatch):
    app = SimpleNamespace(
        _exit_check_failures=0,
        _started_at=100,
        _shut_down=False,
        updates=SimpleNamespace(download_active=False),
        quit=Mock(),
    )
    game = Mock(return_value=False)
    task = Mock()
    monkeypatch.setattr(follow, "game_running", game)
    monkeypatch.setattr(follow, "LogonTask", lambda: task)
    monkeypatch.setattr("nightreign_overlay.app.time", SimpleNamespace(monotonic=lambda: 159.99))
    Application._check_game_exit(app)
    game.assert_not_called()
    monkeypatch.setattr("nightreign_overlay.app.time", SimpleNamespace(monotonic=lambda: 160))
    game.side_effect = OSError("session unavailable")
    Application._check_game_exit(app)
    app.quit.assert_not_called()
    game.side_effect = None
    task.enabled.return_value = False
    Application._check_game_exit(app)
    task.enabled.return_value = True
    game.return_value = True
    Application._check_game_exit(app)
    app.quit.assert_not_called()
    game.return_value = False
    app.updates.download_active = True
    Application._check_game_exit(app)
    app.quit.assert_not_called()
    app.updates.download_active = False
    Application._check_game_exit(app)
    app.quit.assert_called_once()


def test_local_switch_placement_reset_and_failure(follow, store, qapp, monkeypatch):
    task = Mock()
    task.enabled.return_value = False
    monkeypatch.setattr(follow, "LogonTask", lambda: task)
    monkeypatch.setattr(settings.InfoBar, "error", Mock())
    manager = PluginManager(store, Translator("zh_CN"), ServiceRegistry(), EventBus())
    config = store.bind(AppConfig, "app")
    page = settings.SettingsPage(config, manager, supports_game_follow=True)
    try:
        changes = []
        page.gameFollowChanged.connect(changes.append)
        card = next(c for c in page.findChildren(ConfigSwitchCard) if c.item.key == "follow_game")
        assert not card.contentLabel.text()
        layout = card.parentWidget().cardLayout
        assert layout.itemAt(layout.indexOf(card) - 1).widget().item is config.theme_color
        assert not card.switchButton.isChecked()
        card.switchButton.setChecked(True)
        page._reset_settings()
        assert task.configure.call_args_list == [call(True), call(False)]
        task.configure.side_effect = OSError()
        card.switchButton.setChecked(True)
        assert not card.switchButton.isChecked()
        settings.InfoBar.error.assert_called_once()
        assert changes == [True, False]
    finally:
        delete_qobjects(page, manager)


def test_watcher_reconnects_after_scheduler_outage(follow, monkeypatch, caplog):
    task = Mock()
    task.enabled.side_effect = [True, False]
    connect = Mock(side_effect=[OSError("scheduler offline"), task])
    monkeypatch.setattr(follow, "LogonTask", connect)
    monkeypatch.setattr(follow, "game_running", lambda: False)
    sleep = Mock()
    monkeypatch.setattr(follow, "time", SimpleNamespace(monotonic=lambda: 0, sleep=sleep))
    with caplog.at_level("INFO", logger=follow.log.name):
        follow.watch_game()
    assert connect.call_count == 2
    assert sleep.call_args_list == [call(5), call(5)]
    assert "scheduler offline" in caplog.text
    assert "recovered" in caplog.text


def test_watcher_records_failed_child_and_honors_cooldown(follow, monkeypatch, caplog):
    task = Mock()
    task.enabled.side_effect = [True, True, True, False]
    monkeypatch.setattr(follow, "LogonTask", lambda: task)
    monkeypatch.setattr(follow, "game_running", lambda: True)
    monkeypatch.setattr(follow, "time", SimpleNamespace(monotonic=lambda: 0, sleep=Mock()))
    launch = Mock()
    launch.return_value.poll.return_value = 7
    monkeypatch.setattr(follow.subprocess, "Popen", launch)
    follow.watch_game()
    launch.assert_called_once()
    assert "exit=7" in caplog.text


def test_installer_retries_watcher_restart(follow, monkeypatch):
    from nightreign_overlay.platforms import windows_update as installer

    task = Mock()
    task.Run.side_effect = [OSError("busy"), None]
    monkeypatch.setattr(installer, "LogonTask", lambda: SimpleNamespace(lookup=lambda: task))
    monkeypatch.setattr(installer, "time", SimpleNamespace(sleep=Mock()))
    installer._resume_watcher()
    assert task.Run.call_count == 2
