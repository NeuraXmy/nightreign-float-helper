"""Exercise the actual Qt composition root in isolation, without live input, IPC or capture."""

import os
import subprocess
import sys


def test_builtin_runtime_snapshot(tmp_path):
    script = """
import json
from argparse import Namespace
from types import SimpleNamespace
from PyQt6.QtWidgets import QApplication
from nightreign_overlay import app
from nightreign_overlay.platforms.base import PlatformBackend
from nightreign_overlay.plugins.input.plugin import InputPlugin
from nightreign_overlay.plugins.capture.plugin import CapturePlugin
from nightreign_overlay.plugins.audio_capture.plugin import AudioCapturePlugin
from nightreign_overlay.plugins.p2p_latency import plugin as p2p
from nightreign_overlay.plugins.steam_recovery import plugin as recovery

from PyQt6.QtWidgets import QWidget
from nightreign_overlay.ui.pages.about import AboutPage

class Window(QWidget):
    is_present = False
    def __init__(self, config, plugins, *args, **kwargs):
        super().__init__()
        self.aboutPage = AboutPage(config, self, store=plugins.config_store)

# Native frameless window handles are not available on the offscreen platform.
app.MainWindow = Window
app.Application._connect_signals = lambda self: None
app.create_backend = PlatformBackend
InputPlugin._start_keyboard_listener = lambda self: None
CapturePlugin._start_stream = lambda self: None
AudioCapturePlugin._start = lambda self: None
p2p.P2PService.start = lambda self: None
p2p.sys = recovery.sys = SimpleNamespace(platform="test")
qt = QApplication([])
instance = app.SingleInstance("test")
application = app.Application(qt, instance, Namespace(debug=True, minimized=True))
try:
    manager = application.plugins
    manager.start()
    for record in manager.records():
        if manager.is_user_toggleable(record.id):
            manager.set_enabled(record.id, True)
    snapshot = application.window.aboutPage.runtime_snapshot()
    json.dumps(snapshot, allow_nan=False)
    assert snapshot["screens"]
    assert not snapshot["discovery_errors"]
    for key, plugin in snapshot["plugins"].items():
        assert plugin["state"] == "active", (key, plugin, manager.get(key).error)
        assert "snapshot_error" not in plugin, (key, plugin)
    assert snapshot["plugins"]["capture"]["runtime"]["frame"] is None
    assert snapshot["overlays"]
    for overlay in snapshot["overlays"]:
        assert "geometry" in overlay, overlay
finally:
    application._shutdown()
"""
    result = subprocess.run(
        [sys.executable, "-X", "faulthandler", "-c", script],
        capture_output=True,
        text=True,
        timeout=45,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "NROH_DATA_DIR": str(tmp_path)},
    )
    assert result.returncode == 0, result.stderr[:4000]
