"""Application bootstrap: wires core services, plugins and the main window together."""

from __future__ import annotations

import os
import sys
import time
from argparse import Namespace
from collections.abc import Sequence

import cv2
from PyQt6.QtCore import PYQT_VERSION_STR, QLocale, QObject, QProcess, Qt, QTimer, qVersion
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import QApplication, QSystemTrayIcon
from qfluentwidgets import FluentTranslator

from nightreign_overlay.core import i18n
from nightreign_overlay.core.app_config import APP_CONFIG_NAMESPACE, AppConfig
from nightreign_overlay.core.config import ConfigStore
from nightreign_overlay.core.crash_diagnostics import latest_unshown_fatal_log, mark_fatal_log_shown
from nightreign_overlay.core.debug import DebugImageApi, DebugImageService
from nightreign_overlay.core.events import EventBus
from nightreign_overlay.core.game_window import ForegroundPolicy, GameWindowMonitor
from nightreign_overlay.core.log import get_logger, set_log_level
from nightreign_overlay.core.notifications import DiagnosticNotice
from nightreign_overlay.core.paths import resource_path, settings_file, user_data_dir
from nightreign_overlay.core.runtime_diagnostics import event
from nightreign_overlay.core.services import ServiceRegistry
from nightreign_overlay.core.single_instance import SingleInstance
from nightreign_overlay.meta import APP_AUTHOR, APP_ID, APP_NAME, APP_VERSION
from nightreign_overlay.platforms import PlatformBackend, create_backend
from nightreign_overlay.platforms.shell import configure_taskbar_identity
from nightreign_overlay.plugin import PluginManager, PluginState
from nightreign_overlay.plugins.capture.api import CaptureSetupApi
from nightreign_overlay.plugins.steam_recovery.api import RecoveryStopped
from nightreign_overlay.ui.components.notifications import DiagnosticNotices
from nightreign_overlay.ui.components.updates import UpdateController
from nightreign_overlay.ui.main_window import MainWindow
from nightreign_overlay.ui.overlay import OverlayManager
from nightreign_overlay.ui.theme import app_icon, apply_theme
from nightreign_overlay.ui.tray import TrayIcon

log = get_logger(__name__)
# Two-stage OpenCV thread cap:
# 1. Startup ceiling (applied in run() before AppConfig exists) keeps initial pools bounded.
_OPENCV_THREAD_LIMIT = 8
# 2. Gameplay ceiling (applied in Application.__init__ once cpu_scheduling is known, before
#    any plugin spawns workers) prevents OpenCV from thrashing L3 cache or starving the game.
_OPENCV_THREAD_LIMIT_DEFAULT = 4
_OPENCV_THREAD_LIMIT_EFFICIENCY = 2


def resolve_language(setting: str) -> str:
    return i18n.match_language(QLocale.system().name()) if setting == "auto" else setting


class Application(QObject):
    """Owns every long-lived object of a running instance."""

    def __init__(self, qt_app: QApplication, instance: SingleInstance, args: Namespace) -> None:
        super().__init__()
        self._qt_app = qt_app
        self._instance = instance
        self._args = args
        self._started_at = time.monotonic()
        self._shut_down = False
        self._window_hidden_for_selection = False

        self.store = ConfigStore(settings_file(), self)
        self.config = self.store.bind(AppConfig, APP_CONFIG_NAMESPACE)
        if not args.debug:
            set_log_level(self.config.log_level.value)

        self.backend = create_backend()
        self._presence = None
        if self.backend.supports_game_follow:
            from nightreign_overlay.platforms.windows_game_follow import Presence

            try:
                self._presence = Presence()
            except OSError:
                log.exception("Could not signal helper presence to game watcher")
        efficiency_only = self.config.cpu_scheduling.value == "efficiency_cores"
        cpu_scheduling = (
            self.backend.configure_cpu_scheduling(efficiency_only)
            if self.backend.supports_cpu_scheduling
            else None
        )
        # Apply the gameplay-tuned OpenCV thread cap before any plugins or worker threads start.
        _configure_opencv_threads(_opencv_thread_cap(efficiency_only))

        self._cpu_scheduling = cpu_scheduling.value if cpu_scheduling else None
        event(
            "platform_ready",
            backend=self.backend.name,
            cpu_scheduling=self._cpu_scheduling,
            efficiency_requested=efficiency_only,
        )
        self._init_translations()
        apply_theme(self.config)

        self.events = EventBus(self)
        self.services = ServiceRegistry(self)
        self.game_monitor = GameWindowMonitor(self.backend, self.events, parent=self)
        self.overlays = OverlayManager(self.backend, self.config, self.game_monitor, self)
        self.services.register(PlatformBackend, self.backend)
        self.services.register(AppConfig, self.config)
        self.services.register(GameWindowMonitor, self.game_monitor)
        self.services.register(ForegroundPolicy, self.overlays.foreground)
        self.services.register(OverlayManager, self.overlays)
        self.debug_images = DebugImageService(self.config.debug_images_enabled)
        self.services.register(DebugImageApi, self.debug_images)

        self.plugins = PluginManager(self.store, self.translator, self.services, self.events, self)
        self.plugins.discover()
        self.plugins.load_all()

        event("main_window_init")
        self.window = MainWindow(
            self.config,
            self.plugins,
            self.overlays,
            self.game_monitor,
            self.services,
            cpu_scheduling=cpu_scheduling,
            supports_game_follow=self.backend.supports_game_follow,
        )
        self.window.aboutPage.runtime_snapshot = self.diagnostic_snapshot
        self.notices = DiagnosticNotices(self.window)
        self.events.subscribe(DiagnosticNotice, self.notices.add)
        self._recovery_stop_seen = set()
        self.events.subscribe(RecoveryStopped, self._on_recovery_stopped)
        self.updates = UpdateController(self.window, self, config=self.config)
        self.updates.installRequested.connect(self.quit)
        self.updates.busyChanged.connect(self.window.aboutPage.set_update_busy)
        self.window.aboutPage.checkUpdatesRequested.connect(self.updates.check)
        self.window.aboutPage.changelogRequested.connect(lambda: self.updates.check(history=True))
        self.tray = TrayIcon(self.window) if QSystemTrayIcon.isSystemTrayAvailable() else None
        self._connect_signals()

    def diagnostic_snapshot(self) -> dict[str, object]:
        policy = self.overlays.foreground
        overlays = []
        for window in self.overlays.windows():
            try:
                overlays.append(window.diagnostic_snapshot())
            except Exception as error:
                overlays.append({"class": type(window).__name__, "snapshot_error": type(error).__name__})
        return {
            "cpu_scheduling": self._cpu_scheduling,
            "pid": os.getpid(),
            "uptime_s": round(time.monotonic() - self._started_at, 2),
            "backend": self.backend.name,
            "qt_platform": self._qt_app.platformName(),
            "qt": qVersion(),
            "pyqt": PYQT_VERSION_STR,
            "opencv": cv2.__version__,
            "opencv_threads": cv2.getNumThreads(),
            "screens": [
                {
                    "primary": screen == self._qt_app.primaryScreen(),
                    "geometry": screen.geometry().getRect(),
                    "available": screen.availableGeometry().getRect(),
                    "pixel_ratio": screen.devicePixelRatio(),
                    "logical_dpi": screen.logicalDotsPerInch(),
                }
                for screen in self._qt_app.screens()
            ],
            "game": {
                "supported": self.game_monitor.supported,
                "open": self.game_monitor.is_window_open,
                "foreground": self.game_monitor.is_foreground,
                "detection_allowed": policy.detection_allowed,
                "display_allowed": policy.display_allowed,
                "input_allowed": policy.input_allowed,
                "ui_active": policy.ui_active,
            },
            "overlays": overlays,
            "debug_images": self.debug_images.diagnostic_snapshot(),
            "settings": self.store.diagnostic_snapshot(),
            **self.plugins.diagnostic_snapshot(),
        }

    def _init_translations(self) -> None:
        language = resolve_language(self.config.language.value)
        self.translator = i18n.Translator(language)
        self.translator.load_dir(i18n.CORE_NAMESPACE, resource_path("i18n"))
        i18n.install(self.translator)
        # Built-in strings of qfluentwidgets ("On", "Off", dialogs...).
        self._fluent_translator = FluentTranslator(QLocale(language))
        self._qt_app.installTranslator(self._fluent_translator)
        log.info("Language: %s", language)

    def _connect_signals(self) -> None:
        self.store.saveFailed.connect(self._on_settings_save_failed)
        self._instance.activationRequested.connect(self.window.bring_to_front)
        self.overlays.mainWindowRequested.connect(self.window.bring_to_front)
        self.overlays.mainWindowHideRequested.connect(self._hide_window_for_selection)
        self.overlays.mainWindowShowRequested.connect(self._restore_window_after_selection)
        self.overlays.quitRequested.connect(self.quit)
        self.window.quitRequested.connect(self.quit)
        self.window.hiddenToTray.connect(self._on_hidden_to_tray)
        self.window.settingsPage.restartRequested.connect(self.restart)
        if self.backend.supports_game_follow and getattr(self._args, "game_launched", False):
            from nightreign_overlay.platforms.windows_game_follow import POLL_SECONDS

            log.info("Launched by game watcher; enabling automatic exit checks")
            self._exit_check_failures = 0
            self._follow_timer = QTimer(self)
            self._follow_timer.setTimerType(Qt.TimerType.PreciseTimer)
            self._follow_timer.timeout.connect(self._check_game_exit)
            self._follow_timer.start(POLL_SECONDS * 1000)
            self.window.settingsPage.gameFollowChanged.connect(self._set_game_follow)
        foreground = self.overlays.foreground
        self.window.presenceChanged.connect(lambda present: foreground.set_ui_active("main_window", present))
        self.window.presenceChanged.connect(self._schedule_capture_setup)
        self.window.presenceChanged.connect(self.notices.show_pending)
        if self.tray is not None:
            self.tray.showRequested.connect(self.window.bring_to_front)
            self.tray.toggleRequested.connect(self.window.toggle_visibility)
            self.tray.quitRequested.connect(self.quit)
            self.tray.menu.aboutToShow.connect(lambda: foreground.set_ui_active("tray_menu", True))
            self.tray.menu.aboutToHide.connect(lambda: foreground.set_ui_active("tray_menu", False))
        self._qt_app.aboutToQuit.connect(self._shutdown)

    def _on_recovery_stopped(self, event: RecoveryStopped) -> None:
        key = event.target or event.transaction
        if key in self._recovery_stop_seen:
            return
        self._recovery_stop_seen.add(key)
        self.notices.add(
            DiagnosticNotice(
                i18n.tr("recovery_stopped.title"), i18n.tr("recovery_stopped.content"), persistent=True
            )
        )

    def _schedule_capture_setup(self, present: bool) -> None:
        setup = self.services.get(CaptureSetupApi)
        if present and setup is not None:
            QTimer.singleShot(
                0,
                lambda: (
                    setup.prompt_initial_setup(self.window)
                    if not self._shut_down and self.window.is_present
                    else None
                ),
            )

    def _on_settings_save_failed(self, error: str) -> None:
        self.notices.add(
            DiagnosticNotice(
                i18n.tr("settings_save.failed_title"),
                i18n.tr("settings_save.failed_content", error=error),
                persistent=True,
            )
        )

    def start(self) -> None:
        log.info(
            "%s %s starting (platform=%s, transparent overlays=%s)",
            APP_NAME,
            APP_VERSION,
            self.backend.name,
            self.overlays.transparent_mode,
        )
        self.game_monitor.start()
        self.plugins.start()
        event("plugins_started", states={record.id: record.state for record in self.plugins.records()})
        self.plugins.stateChanged.connect(self._record_plugin_state)
        if crash := latest_unshown_fatal_log(user_data_dir() / "crashes"):
            path, reason = crash
            self.notices.add(
                DiagnosticNotice(
                    i18n.tr("diagnostics.crash_title"),
                    i18n.tr("diagnostics.crash_content", reason=i18n.tr(f"diagnostics.crash_{reason}")),
                    persistent=True,
                    on_shown=lambda: mark_fatal_log_shown(path),
                )
            )
        if self.store.load_failed:
            backup = self.store.load_backup
            content = (
                i18n.tr("diagnostics.settings_backup", name=backup.name)
                if backup
                else i18n.tr("diagnostics.settings_no_backup")
            )
            self.notices.add(
                DiagnosticNotice(i18n.tr("diagnostics.settings_title"), content, persistent=True)
            )
        failed = [
            self.plugins.display_name(record.id)
            for record in self.plugins.records()
            if self.plugins.is_enabled(record.id) and record.state != PluginState.ACTIVE
        ]
        if failed:
            self.notices.add(
                DiagnosticNotice(
                    i18n.tr("diagnostics.plugins_title"),
                    i18n.tr("diagnostics.plugins_failed", names=", ".join(failed)),
                )
            )
        if self.tray is not None:
            self.tray.show()
        minimized = self._args.minimized or self.config.start_minimized.value
        if not minimized or self.tray is None:
            self.window.show()
        self.updates.start(self.config.auto_check_updates.value)

    def _record_plugin_state(self, plugin_id: str) -> None:
        if not self._shut_down and (record := self.plugins.get(plugin_id)):
            event("plugin_state", plugin=plugin_id, state=record.state)

    def _set_game_follow(self, enabled: bool) -> None:
        if enabled:
            self._follow_timer.start()
        else:
            self._follow_timer.stop()

    def _check_game_exit(self) -> None:
        from nightreign_overlay.platforms.windows_game_follow import COOLDOWN_SECONDS, LogonTask, game_running

        if self._shut_down or time.monotonic() - self._started_at < COOLDOWN_SECONDS:
            return
        if self.updates.download_active:
            return
        try:
            should_exit = not game_running() and LogonTask().enabled()
        except Exception:
            self._exit_check_failures += 1
            if self._exit_check_failures == 1 or self._exit_check_failures % 12 == 0:
                log.exception("Game exit check failed; keeping the helper open")
            return
        self._exit_check_failures = 0
        if should_exit:
            log.info("Game closed; exiting automatically")
            self.quit()

    def quit(self) -> None:
        self.window.prepare_quit()
        self._shutdown()
        self._qt_app.quit()

    def restart(self) -> None:
        event("restart")
        log.info("Restarting")
        self._shutdown()
        # Free the single instance key first, otherwise the new process would just activate this one.
        self._instance.release()
        if getattr(sys, "frozen", False):
            program, arguments = sys.executable, sys.argv[1:]
        else:
            program, arguments = sys.executable, sys.orig_argv[1:]
        if not QProcess.startDetached(program, arguments, os.getcwd())[0]:
            log.error("Failed to restart: could not start %s", program)
        self.window.prepare_quit()
        self._qt_app.quit()

    def _shutdown(self) -> None:
        if self._shut_down:
            return
        self._shut_down = True
        event("shutdown_begin")
        self.notices.stop()
        self.updates.shutdown()
        self.plugins.shutdown()
        self.debug_images.close()
        self.game_monitor.stop()
        if self.tray is not None:
            self.tray.hide()
        self.store.flush()
        if self._presence is not None:
            self._presence.close()
        event("shutdown_complete")
        log.info("Shut down")

    def _hide_window_for_selection(self) -> None:
        # Only the main window leaves the screen; overlays stay so their position can be referenced.
        self._window_hidden_for_selection = self.window.isVisible() and not self.window.isMinimized()
        if self._window_hidden_for_selection:
            self.window.hide()

    def _restore_window_after_selection(self) -> None:
        # A selection started from the game via hotkey must not pull the main window over it.
        if self._window_hidden_for_selection:
            self._window_hidden_for_selection = False
            self.window.bring_to_front()

    def _on_hidden_to_tray(self) -> None:
        if self.tray is None or self.config.tray_hint_shown.value:
            return
        self.tray.notify(APP_NAME, i18n.tr("tray.hidden_hint"))
        self.config.tray_hint_shown.set(True)


def _opencv_thread_cap(efficiency_only: bool) -> int:
    """Return the runtime OpenCV thread limit for the active CPU scheduling mode."""
    return _OPENCV_THREAD_LIMIT_EFFICIENCY if efficiency_only else _OPENCV_THREAD_LIMIT_DEFAULT


def _configure_opencv_threads(limit: int = _OPENCV_THREAD_LIMIT) -> None:
    """Clamp OpenCV's global thread pool without ever increasing initial parallelism."""
    # This is process-wide, not safe to change while capture/detection workers are running.
    default = cv2.getNumThreads()
    if default > limit:
        cv2.setNumThreads(limit)
    log.info(
        "OpenCV parallel threads: %d (initial: %d, cap: %d)",
        cv2.getNumThreads(),
        default,
        limit,
    )


def run(argv: Sequence[str], args: Namespace) -> int:
    event("qt_init", qt=qVersion(), pyqt=PYQT_VERSION_STR, opencv=cv2.__version__)
    configure_taskbar_identity()
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    qt_app = QApplication(list(argv))
    qt_app.setApplicationName(APP_NAME)
    qt_app.setApplicationVersion(APP_VERSION)
    qt_app.setOrganizationName(APP_AUTHOR)
    qt_app.setWindowIcon(app_icon())
    qt_app.setQuitOnLastWindowClosed(False)

    instance = SingleInstance(APP_ID)
    if not instance.acquire():
        event("instance_not_acquired")
        log.info("Another instance is already running; asked it to show itself")
        return 0

    _configure_opencv_threads()
    event("application_init")
    app = Application(qt_app, instance, args)
    app.start()
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        from nightreign_overlay.platforms.windows_update import confirm_startup

        QTimer.singleShot(1000, confirm_startup)
    event("event_loop_start")
    code = qt_app.exec()
    event("event_loop_exit", code=code)
    return code
