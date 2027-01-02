"""Offline update playground. Run in its own process via preview_update.bat."""

import io
import json
import os
import random
import shutil
import tempfile
import time
import zipfile
from contextlib import chdir
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from PyQt6.QtCore import QTimer, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import QApplication, QMessageBox, QVBoxLayout, QWidget
from qfluentwidgets import BodyLabel, ComboBox, PrimaryPushButton, PushButton, SubtitleLabel
from scripts.build_update_assets import build

from nightreign_overlay.core import i18n, update_download, updates
from nightreign_overlay.core import update_files as files
from nightreign_overlay.core.config import ConfigStore
from nightreign_overlay.core.paths import resource_path
from nightreign_overlay.meta import APP_ID
from nightreign_overlay.ui.components import updates as ui
from nightreign_overlay.ui.theme import app_icon, apply_theme

OLD, NEW = "v1.1.3", "v1.2.0"
MIB = 1024**2
SCENARIOS = {
    "cnb": "增量更新 · CNB 更快",
    "github": "增量更新 · GitHub 更快",
    "switch": "首选源中断 · 自动换源",
    "fallback": "增量包损坏 · 回退到完整包",
    "full": "没有匹配的增量包",
    "rollback": "新版启动失败 · 回滚",
}
PERSONAL = "bin/我的文件.txt"


def fixtures(root):
    base = root / "base"
    for name in files._REQUIRED:
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"Preview only - not executable")
    (base / "_internal/shared.dat").write_bytes(bytes(5 * MIB))
    files.write_inventory(base, OLD)
    manifest = base / files.MANIFEST
    index = json.loads(manifest.read_bytes())
    index["manifest_sha256"] = files.digest(manifest)
    target = root / "target"
    shutil.copytree(base, target)
    (target / files.EXE).write_bytes(b"Preview version 2")
    (target / "bin/demo.dat").write_bytes(random.Random(42).randbytes(4 * MIB))
    files.write_inventory(target, NEW)
    full = root / f"{APP_ID}-{NEW}-windows-x64.zip"
    with zipfile.ZipFile(full, "w") as archive:
        for name in files.inventory(target):
            archive.write(target / name, f"{APP_ID}/{name}")
    build(full, NEW, [index], root / "patches")
    return full, next((root / "patches").glob("*.zip"))


class Mirror(io.BytesIO):
    def __init__(self, request, data, scenario):
        super().__init__(data)
        self.url = request.full_url
        self.headers = {"Content-Length": str(len(data))}
        fast = ("cnb.cool" in self.url) == (scenario != "github")
        self.rate = (1.6 if fast else 0.75) * MIB
        self.interrupt = scenario == "switch" and fast and not request.has_header("Range")

    def read(self, size):
        if self.interrupt and self.tell() >= MIB:
            raise OSError("模拟连接中断")
        block = super().read(min(size, 128 * 1024))
        time.sleep(len(block) / self.rate)
        return block

    read1 = read


@dataclass
class Pending:
    archive: Path
    work: Path
    old: dict
    new: dict
    rollback: bool
    result: str = ""

    def cancel(self):
        pass  # No helper process is waiting in the preview.

    def commit(self):
        installed = self.work.parent

        class FailedStartError(OSError):
            pass

        def restart():
            if self.rollback:
                raise FailedStartError("模拟启动失败")

        try:
            files.replace_runtime(installed, self.work, self.old, self.new, restart)
            files.verify(installed, self.new)
            self.result = f"更新成功，已验证 {NEW}"
        except FailedStartError:
            files.verify(installed, self.old)
            self.result = f"模拟启动失败，已回滚并验证 {OLD}"
        except Exception as exc:
            raise OSError(str(exc)) from exc
        files.discard_generated(self.work / "stage", self.new)
        files.discard_generated(self.work / "moved", self.old)
        self.work.rmdir()
        if (installed / PERSONAL).read_bytes() != b"user data":
            raise OSError("测试用户文件发生变化")
        self.result += "，用户文件完好。"


class Preview(QWidget):
    def __init__(self, root):
        super().__init__()
        self.root = root
        self.full, self.patch = fixtures(root)
        self.setWindowTitle("本地更新测试")
        self.setStyleSheet("Preview { background: #202020; }")
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)
        layout.addWidget(SubtitleLabel("本地更新测试", self))
        layout.addWidget(BodyLabel("关闭更新弹窗可切换场景。退出测试后会清理临时目录。", self))
        self.scenario = ComboBox(self)
        self.scenario.addItems(list(SCENARIOS.values()))
        layout.addWidget(self.scenario)
        self.start = PrimaryPushButton("检查更新", self)
        self.start.clicked.connect(self.run)
        layout.addWidget(self.start)
        folder = PushButton("查看本次测试文件和备份", self)
        folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.session))))
        layout.addWidget(folder)
        self.status = BodyLabel(self)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.store = ConfigStore(root / "settings.yaml", self)
        config = self.store.bind(ui.AppConfig, "app")
        apply_theme(config)
        self.controller = ui.UpdateController(self, self, config=config)
        self.controller.installRequested.connect(self.finished)
        self.controller.downloadFinished.connect(self.ready)
        self.controller.checkFinished.connect(self.dialog_opened)
        # Only this standalone process redirects the platform and network boundaries.
        ui.APP_VERSION = ui.update_install.APP_VERSION = OLD
        ui.check_releases = lambda: [self.release]
        update_download.urlopen = updates.urlopen = self.open_asset
        update_download.find_patch = lambda release: update_download.select_patch(
            release, self.session / "installed" / files.MANIFEST
        )
        ui.update_install.supported = lambda: True
        ui.update_install.prepare = self.prepare
        ui.update_install.PendingInstall = Pending
        ui.QStandardPaths = SimpleNamespace(
            StandardLocation=ui.QStandardPaths.StandardLocation,
            writableLocation=lambda _: str(self.session),
        )
        ui.QFileDialog = SimpleNamespace(getSaveFileName=lambda *_: (str(self.session / self.full.name), ""))
        ui.QDesktopServices = SimpleNamespace(openUrl=self.open_link)
        self.run()

    def dialog_opened(self, *_):
        self.controller._dialog.closed.connect(lambda: QTimer.singleShot(0, self.ready))

    def open_link(self, url):
        if url.isLocalFile():
            return QDesktopServices.openUrl(url)
        QMessageBox.information(self, "本地测试 · 手动下载地址", url.toString())

    def bring_to_front(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def run(self):
        self.start.setEnabled(False)
        self.scenario.setEnabled(False)
        self.mode = list(SCENARIOS)[self.scenario.currentIndex()]
        self.session = Path(tempfile.mkdtemp(dir=self.root, prefix="test-"))
        installed = self.session / "installed"
        shutil.copytree(self.root / "base", installed)
        (installed / PERSONAL).write_bytes(b"user data")
        self.status.setText("当前场景为 " + SCENARIOS[self.mode])
        notes = (
            f"### 本地测试 · {SCENARIOS[self.mode]}\n\n"
            f"当前模拟版本 **{OLD}**。点击下方主按钮体验更新，关闭弹窗可中止下载。\n\n"
            "- 测速和下载使用本地数据，手动下载链接只预览地址。\n"
            "- 选择下载完整包时，测试 ZIP 会保存到临时目录。\n"
            "- 安装会实际备份、校验和替换样例文件，模拟程序重启。\n\n"
            "**不会更新正在使用的助手。**"
        )
        self.release = ui.Release(
            NEW,
            notes,
            "github",
            update_download.asset_url("github", NEW, self.full.name),
            self.full.name,
            digest="sha256:" + files.digest(self.full),
            patches={} if self.mode == "full" else {self.patch.name: "sha256:" + files.digest(self.patch)},
        )
        self.controller.check()

    def open_asset(self, request, timeout):
        path = self.patch if request.full_url.endswith(self.patch.name) else self.full
        data = path.read_bytes()
        if self.mode == "fallback" and path == self.patch:
            data = data[:-1] + bytes([data[-1] ^ 1])
        return Mirror(request, data, self.mode)

    def prepare(self, release, archive, cancellation, message):
        data = self.session / "data"
        backups = data / "backups"
        backups.mkdir(parents=True, exist_ok=True)
        previous = Path(tempfile.mkdtemp(dir=backups, prefix=f"{APP_ID}-backup-{OLD}-")) / "previous"
        installed = self.session / "installed"
        files.backup(installed, previous, cancellation.check)
        old = files.inventory(previous)
        work = Path(tempfile.mkdtemp(dir=installed, prefix=".update-"))
        new = files.extract(
            archive,
            work / "stage",
            release.tag,
            cancellation.checksum,
            base=old if archive.name in release.patches else None,
        )
        files.preflight(installed, old, new, data)
        time.sleep(0.8)
        cancellation.check()
        self.pending = Pending(archive, work, old, new, self.mode == "rollback")
        return self.pending

    def finished(self):
        self.controller._dialog.close()
        self.status.setText(self.pending.result)
        self.bring_to_front()

    def ready(self, *_):
        if not self.controller._downloading and not self.controller._dialog.isVisible():
            self.start.setEnabled(True)
            self.scenario.setEnabled(True)

    def closeEvent(self, event):
        self.controller.shutdown()
        super().closeEvent(event)


def main(root):
    os.environ["NROH_DATA_DIR"] = str(root / "data")
    app = QApplication([])
    app.setWindowIcon(app_icon())
    translator = i18n.Translator("zh_CN")
    translator.load_dir(i18n.CORE_NAMESPACE, resource_path("i18n"))
    i18n.install(translator)
    window = Preview(root)
    window.show()
    return app.exec()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="noh-preview-", ignore_cleanup_errors=True) as tmp, chdir(tmp):
        raise SystemExit(main(Path(tmp)))
