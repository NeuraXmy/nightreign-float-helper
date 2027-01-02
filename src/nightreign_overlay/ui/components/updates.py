"""Application-owned background update actions and release dialogs."""

from __future__ import annotations

import errno
import tempfile
import threading
import time
from collections import deque
from html import escape
from pathlib import Path

from PyQt6.QtCore import QObject, QStandardPaths, Qt, QTimer, QUrl, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QDesktopServices, QTextDocument
from PyQt6.QtWidgets import QDialog, QFileDialog, QHBoxLayout, QProgressBar, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    FluentIcon,
    InfoBar,
    PrimaryPushButton,
    PushButton,
    SubtitleLabel,
    isDarkTheme,
    qconfig,
)

from nightreign_overlay.core import update_download, update_install
from nightreign_overlay.core.app_config import AppConfig
from nightreign_overlay.core.i18n import tr
from nightreign_overlay.core.log import get_logger
from nightreign_overlay.core.updates import (
    SOURCE_NAMES,
    DownloadCancellation,
    DownloadCancelledError,
    Release,
    check_releases,
    download_release,
    is_newer,
)
from nightreign_overlay.meta import APP_VERSION, CNB_REPO, REPO_URL
from nightreign_overlay.ui.markdown import MarkdownTextBrowser, configure_markdown_browser

log = get_logger(__name__)


def _failure_detail(exc: Exception) -> str:
    if isinstance(exc, OSError) and (
        exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) in {39, 112}
    ):
        return tr("updates.no_space")
    if isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in {32, 33}:
        return tr("updates.access_denied")
    return str(exc) or type(exc).__name__


class ReleaseDialog(QDialog):
    downloadRequested = pyqtSignal(object)
    fullRequested = pyqtSignal(object)
    skipRequested = pyqtSignal(object)
    closed = pyqtSignal()

    def closeEvent(self, event) -> None:
        self.closed.emit()
        super().closeEvent(event)

    def reject(self) -> None:
        self.closed.emit()
        super().reject()

    def __init__(self, releases: list[Release], update: bool, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("releaseDialog")
        self._apply_theme()
        qconfig.themeChangedFinished.connect(self._apply_theme)
        self.setWindowTitle(tr("updates.available" if update else "updates.changelog"))
        self.resize(700, 560)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)
        layout.addWidget(SubtitleLabel(self.windowTitle(), self))
        self.browser = browser = MarkdownTextBrowser(self)
        browser.setOpenExternalLinks(True)
        sections = []
        for release in releases:
            body = QTextDocument()
            if release.body_is_html:
                body.setHtml(release.body)
            else:
                body.setMarkdown(release.body)
            # Normalize both formats to HTML before composing the document. Qt's
            # Markdown parser can merge a heading with a following HTML block.
            html = body.toHtml().split("<body", 1)[1].split(">", 1)[1].rsplit("</body>", 1)[0]
            sections.append(f"<h2>{escape(release.tag)}</h2>{html}")
        browser.setHtml("<hr>".join(sections))
        configure_markdown_browser(browser)
        layout.addWidget(browser, 1)
        if not update and any(release.limited_history for release in releases):
            limited = BodyLabel(tr("updates.history_limited"), self)
            limited.setWordWrap(True)
            layout.addWidget(limited)
        self.auto_install = update and update_install.supported() and update_install.official(releases[0])
        hint = BodyLabel(
            tr("updates.auto_install_hint" if self.auto_install else "updates.install_hint"), self
        )
        hint.setWordWrap(True)
        hint.setVisible(bool(hint.text()))
        layout.addWidget(hint)
        self.patch = update_download.find_patch(releases[0]) if self.auto_install else None
        links = QHBoxLayout()
        links.setSpacing(10)
        if self.auto_install:
            self.fullButton = PushButton(FluentIcon.DOWNLOAD, tr("updates.full_button"), self)
            self.fullButton.clicked.connect(lambda: self.fullRequested.emit(releases[0]))
            links.addWidget(self.fullButton, 1)
        github = f"{REPO_URL}/releases"
        if update:
            github += f"/tag/{releases[0].tag}"
        self.githubButton = PushButton(FluentIcon.GITHUB, tr("updates.github"), self)
        self.cnbButton = PushButton(FluentIcon.LINK, tr("updates.cnb"), self)
        self.githubButton.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(github)))
        self.cnbButton.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(f"https://cnb.cool/{CNB_REPO}/-/releases"))
        )
        links.addWidget(self.githubButton, 1)
        links.addWidget(self.cnbButton, 1)
        for index in range(links.count()):
            links.itemAt(index).widget().setMinimumHeight(36)
        layout.addLayout(links)
        self.progressLabel = BodyLabel(self)
        self.progressLabel.setWordWrap(True)
        self.progressLabel.setTextFormat(Qt.TextFormat.PlainText)
        self.progressBar = QProgressBar(self)
        self.progressLabel.hide()
        self.progressBar.hide()
        layout.addWidget(self.progressLabel)
        layout.addWidget(self.progressBar)
        buttons = QHBoxLayout()
        if update:
            release = releases[0]
            label = (
                tr("updates.incremental" if self.patch else "updates.install")
                if self.auto_install
                else tr("updates.full_button")
            )
            icon = FluentIcon.UPDATE if self.auto_install else FluentIcon.DOWNLOAD
            self.downloadButton = PrimaryPushButton(icon, label, self)
            self.downloadButton.setMinimumSize(186, 42)
            self.downloadButton.setEnabled(bool(release.download_url))
            self.downloadButton.clicked.connect(lambda: self.downloadRequested.emit(release))
            buttons.addWidget(self.downloadButton)
            self.skipButton = PushButton(FluentIcon.RIGHT_ARROW, tr("updates.skip"), self)
            self.skipButton.setMinimumSize(130, 38)
            self.skipButton.clicked.connect(lambda: self.skipRequested.emit(release))
            buttons.addWidget(self.skipButton)
        buttons.addStretch()
        close = PushButton(FluentIcon.CLOSE, tr("updates.close"), self)
        close.setMinimumSize(100, 38)
        close.clicked.connect(self.close)
        buttons.addWidget(close)
        layout.addLayout(buttons)

    def _apply_theme(self) -> None:
        background = "#202020" if isDarkTheme() else "#f9f9f9"
        self.setStyleSheet(f"QDialog#releaseDialog {{ background-color: {background}; }}")


class UpdateController(QObject):
    """Only signal emission crosses threads; all widgets and configuration stay on GUI thread."""

    checkFinished = pyqtSignal(object, str)
    downloadFinished = pyqtSignal(object, str)
    downloadProgress = pyqtSignal(object, object)
    busyChanged = pyqtSignal(bool)
    preparing = pyqtSignal()
    transferStatus = pyqtSignal(str, str)
    installRequested = pyqtSignal()

    def __init__(
        self, window: QWidget, parent: QObject | None = None, *, config: AppConfig | None = None
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._window = window
        self._busy = False
        self._downloading = False
        self._cancellation: DownloadCancellation | None = None
        self._downloaded_bytes = 0
        self._total_bytes = 0
        self._speed_samples: deque[tuple[float, int]] = deque()
        self._speed_timer = QTimer(self)
        self._speed_timer.setInterval(500)
        self._speed_timer.timeout.connect(self._refresh_download_status)
        self._manual = False
        self._history = False
        self._closed = False
        self._dialog: ReleaseDialog | None = None
        self.checkFinished.connect(self._checked)
        self.downloadFinished.connect(self._downloaded)
        self.downloadProgress.connect(self._progress)
        self.preparing.connect(self._preparing)
        self.transferStatus.connect(self._transfer_status)
        self._transfer_label = ""

    @property
    def download_active(self) -> bool:
        return self._downloading

    def start(self, enabled: bool) -> None:
        if enabled:
            QTimer.singleShot(0, lambda: self.check(manual=False))

    def shutdown(self) -> None:
        self._closed = True
        if self._dialog:
            self._dialog.close()

    def check(self, *, manual: bool = True, history: bool = False) -> None:
        if self._closed:
            return
        # A user action during the startup probe adopts the running request.
        self._manual |= manual
        self._history |= history
        if self._busy:
            return
        self._busy = True
        self.busyChanged.emit(True)

        def work() -> None:
            try:
                result = check_releases()
            except Exception as error:
                log.warning("Update check failed: %s", error)
                self.checkFinished.emit(None, str(error))
            else:
                self.checkFinished.emit(result, "")

        threading.Thread(target=work, daemon=True).start()

    @pyqtSlot(object, str)
    def _checked(self, releases: list[Release] | None, error: str) -> None:
        self._busy = False
        self.busyChanged.emit(False)
        manual, history = self._manual, self._history
        self._manual = self._history = False
        if self._closed:
            return
        if not releases:
            if manual:
                InfoBar.error(
                    tr("updates.title"),
                    tr("updates.failed") + "\n" + error,
                    parent=self._window,
                    duration=10000,
                )
            return
        newer = is_newer(releases[0].tag, APP_VERSION)
        skipped = self._config.skipped_update_version.value if self._config else ""
        if not manual and not history and skipped and not is_newer(releases[0].tag, skipped):
            log.info("Automatic update notification skipped: version=%s skipped=%s", releases[0].tag, skipped)
            return
        if history or newer:
            if self._downloading and self._dialog:
                self._window.bring_to_front()
                self._dialog.show()
                return
            if self._dialog:
                self._dialog.close()
                self._dialog.deleteLater()
            self._window.bring_to_front()
            self._dialog = ReleaseDialog(releases if history else releases[:1], not history, self._window)
            self._dialog.downloadRequested.connect(self._download)
            self._dialog.fullRequested.connect(self._save_full)
            self._dialog.skipRequested.connect(self._skip_version)
            self._dialog.closed.connect(self._cancel_download)
            self._dialog.show()
        elif manual:
            InfoBar.success(tr("updates.title"), tr("updates.latest"), parent=self._window)

    @pyqtSlot(object)
    def _skip_version(self, release: Release) -> None:
        if self._config:
            self._config.skipped_update_version.set(release.tag)
            log.info("Update version skipped for automatic checks: version=%s", release.tag)
        if self._dialog:
            self._dialog.close()

    @pyqtSlot(object)
    def _save_full(self, release: Release) -> None:
        self._download(release, save_only=True)

    @pyqtSlot(object)
    def _download(self, release: Release, *, save_only: bool = False) -> None:
        if self._downloading:
            return
        install = bool(
            not save_only and self._dialog and self._dialog.auto_install and update_install.official(release)
        )
        patch = self._dialog.patch if install else None
        failure_message = tr("updates.install_failed")
        if install:
            try:
                downloads = Path(
                    QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
                )
                downloads.mkdir(parents=True, exist_ok=True)
                filename = str(Path(tempfile.mkdtemp(dir=downloads, prefix="Nightreign-")) / release.filename)
            except OSError as exc:
                log.exception("Cannot create update download directory")
                InfoBar.error(tr("updates.title"), _failure_detail(exc), parent=self._window)
                return
        else:
            filename, _ = QFileDialog.getSaveFileName(
                self._window, tr("updates.save"), release.filename, "ZIP (*.zip)"
            )
        if not filename:
            return
        self._transfer_label = ""
        self._downloading = True
        self._downloaded_bytes = self._total_bytes = 0
        self._speed_samples.clear()
        self._speed_samples.append((time.monotonic(), 0))
        self._speed_timer.start()
        cancellation = self._cancellation = DownloadCancellation()
        if self._dialog:
            self._set_buttons(False)
        self._progress(0, 0)

        def work() -> None:
            started = time.monotonic()
            log.info(
                "Update download started: version=%s source=%s destination=%s",
                release.tag,
                release.source,
                filename,
            )
            for candidate in [patch, None] if patch else [None]:
                path = None
                try:
                    cancellation.check()
                    destination = Path(filename)
                    if candidate:
                        destination = destination.with_name(candidate.name)
                    if update_download.canonical(release):
                        path = update_download.download_best(
                            release,
                            destination,
                            self.downloadProgress.emit,
                            cancellation,
                            self.transferStatus.emit,
                            candidate,
                        )
                    else:
                        path = download_release(
                            release, destination, self.downloadProgress.emit, cancellation
                        )
                    log.info(
                        "Update download completed: version=%s source=%s destination=%s elapsed=%.1fs",
                        release.tag,
                        cancellation.source or release.source,
                        path,
                        time.monotonic() - started,
                    )
                    if install:
                        self.preparing.emit()
                        pending = update_install.prepare(release, path, cancellation, failure_message)
                        self.downloadFinished.emit(pending, "")
                    else:
                        self.downloadFinished.emit(path, "")
                    return
                except DownloadCancelledError:
                    log.info(
                        "Update download cancelled: version=%s source=%s",
                        release.tag,
                        cancellation.source or release.source,
                    )
                    self.downloadFinished.emit(None, "")
                    return
                except Exception as error:
                    log.warning(
                        "Update %s failed: version=%s source=%s asset=%s error=%s",
                        "preparation" if path else "download",
                        release.tag,
                        cancellation.source or release.source,
                        candidate.name if candidate else release.filename,
                        error,
                        exc_info=True,
                    )
                    if candidate and (
                        (path is None and not update_download.local_failure(error))
                        or isinstance(error, update_install.InvalidPatchError)
                    ):
                        log.info("Falling back to full ZIP for %s", release.tag)
                        self.transferStatus.emit("fallback", "")
                        continue
                    detail = _failure_detail(error)
                    if path is None and not update_download.local_failure(error):
                        detail = tr("updates.download_failed") + "\n" + detail[:300]
                    self.downloadFinished.emit(path, detail)
                    return

        threading.Thread(target=work, daemon=True).start()

    def _set_buttons(self, enabled: bool) -> None:
        self._dialog.downloadButton.setEnabled(enabled)
        if hasattr(self._dialog, "fullButton"):
            self._dialog.fullButton.setEnabled(enabled)

    @pyqtSlot(str, str)
    def _transfer_status(self, kind: str, source: str) -> None:
        if self._closed or not self._downloading or not self._dialog:
            return
        if not source:
            self._speed_timer.stop()
            self._dialog.progressBar.setRange(0, 0)
            if kind == "fallback":
                self._transfer_label = tr("updates.fallback")
            self._dialog.progressLabel.setText(self._transfer_label or tr("updates.testing"))
            return
        self._transfer_label = tr(f"updates.{kind}", source=SOURCE_NAMES[source])
        self._speed_samples.clear()
        self._speed_samples.append((time.monotonic(), 0))
        self._speed_timer.start()
        self._progress(0, 0)

    @pyqtSlot()
    def _preparing(self) -> None:
        self._speed_timer.stop()
        if self._dialog and not self._closed:
            self._dialog.progressBar.setRange(0, 0)
            self._dialog.progressLabel.setText(tr("updates.preparing"))

    @pyqtSlot()
    def _cancel_download(self) -> None:
        self._speed_timer.stop()
        if self._downloading and self._cancellation:
            self._cancellation.cancel()

    @pyqtSlot(object, object)
    def _progress(self, downloaded: int, total: int) -> None:
        if self._cancellation:
            try:
                self._cancellation.check()
            except DownloadCancelledError:
                return
        if self._closed or not self._downloading or not self._dialog:
            return
        self._downloaded_bytes, self._total_bytes = downloaded, total
        self._dialog.progressBar.show()
        self._dialog.progressLabel.show()
        self._dialog.progressBar.setRange(0, 100 if total > 0 else 0)
        if total > 0:
            self._dialog.progressBar.setValue(min(100, downloaded * 100 // total))
        self._refresh_download_status()

    @pyqtSlot()
    def _refresh_download_status(self) -> None:
        if self._closed or not self._downloading or not self._dialog:
            return
        now = time.monotonic()
        self._speed_samples.append((now, self._downloaded_bytes))
        while len(self._speed_samples) > 1 and self._speed_samples[1][0] <= now - 3:
            self._speed_samples.popleft()
        since, previous = self._speed_samples[0]
        speed = max(0, self._downloaded_bytes - previous) / max(now - since, 0.001)
        speed_text = f"{speed / 1048576:.2f} MiB/s" if speed >= 1048576 else f"{speed / 1024:.1f} KiB/s"
        if self._total_bytes > 0:
            text = tr(
                "updates.progress",
                downloaded=f"{self._downloaded_bytes / 1048576:.1f}",
                total=f"{self._total_bytes / 1048576:.1f}",
            )
        else:
            text = tr("updates.downloading")
        self._dialog.progressLabel.setText(" · ".join(filter(None, [self._transfer_label, text, speed_text])))

    @pyqtSlot(object, str)
    def _downloaded(self, path: Path | update_install.PendingInstall | None, error: str) -> None:
        self._downloading = False
        self._speed_timer.stop()
        cancellation, self._cancellation = self._cancellation, None
        if cancellation:
            try:
                cancellation.check()
            except DownloadCancelledError:
                if isinstance(path, update_install.PendingInstall):
                    path.cancel()
                if self._dialog and hasattr(self._dialog, "downloadButton"):
                    self._set_buttons(True)
                    self._dialog.progressBar.hide()
                    self._dialog.progressLabel.hide()
                return
        if isinstance(path, update_install.PendingInstall):
            if self._closed:
                path.cancel()
                return
            try:
                path.commit()
            except OSError as exc:
                log.exception("Installer handoff failed")
                path.cancel()
                error = _failure_detail(exc)
                path = path.archive
            else:
                self.installRequested.emit()
                return
        if self._closed:
            return
        if path and error:
            if self._dialog:
                self._set_buttons(True)
                self._dialog.progressBar.hide()
                key = "updates.patch_blocked" if path.name.startswith("patch-") else "updates.install_blocked"
                self._dialog.progressLabel.setText(tr(key, path=path) + "\n" + error)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))
            return
        if self._dialog and hasattr(self._dialog, "downloadButton"):
            self._set_buttons(True)
            self._dialog.progressBar.setRange(0, 100)
            if path is None:
                self._dialog.progressBar.hide()
                self._dialog.progressLabel.setText(error or tr("updates.download_failed"))
            else:
                self._dialog.progressBar.setValue(100)
                self._dialog.progressLabel.setText(tr("updates.saved", path=path))
        if path is None:
            InfoBar.error(
                tr("updates.title"),
                escape(error or tr("updates.download_failed")),
                parent=self._window,
                duration=8000,
            )
        else:
            InfoBar.success(
                tr("updates.title"), tr("updates.saved", path=path), parent=self._window, duration=8000
            )
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))
