"""The launch marker must reach app.log before the UI imports."""

import subprocess
import sys

import pytest

from tests.support.paths import PROJECT_ROOT


@pytest.mark.parametrize("entry", ["module", "script"])
def test_launch_marker_is_logged_before_ui_import(tmp_path, entry):
    data_dir = tmp_path / "custom-data"
    probe = """
import builtins
import os
import runpy
import sys
from pathlib import Path

from nightreign_overlay.meta import APP_NAME, APP_VERSION
from nightreign_overlay.platforms import elevation

entry, data_dir, root = sys.argv[1:]
elevation.ensure_administrator = lambda: None
original_import = builtins.__import__

def verify_launch_marker(name, *args, **kwargs):
    if name == 'qfluentwidgets':
        lines = (Path(data_dir) / 'logs' / 'app.log').read_text(encoding='utf-8').splitlines()
        assert len(lines) == 1, lines
        assert lines[0].endswith(
            '[INFO] nightreign_overlay.startup: '
            f'=== Launching {APP_NAME} {APP_VERSION} (PID {os.getpid()}) ==='
        ), lines[0]
        assert 'nightreign_overlay.app' not in sys.modules
        raise SystemExit(0)
    return original_import(name, *args, **kwargs)

builtins.__import__ = verify_launch_marker
sys.argv = ['helper.exe', '--data-dir', data_dir]
if entry == 'module':
    runpy.run_module('nightreign_overlay', run_name='__main__')
else:
    runpy.run_path(str(Path(root) / 'main.py'), run_name='__main__')
raise AssertionError('UI import was not reached')
"""
    process = subprocess.run(
        [sys.executable, "-c", probe, entry, str(data_dir), str(PROJECT_ROOT)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    assert process.returncode == 0, (process.stdout, process.stderr)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows helper entry points")
@pytest.mark.parametrize(
    "mode,filename", [("--watch-game", "game-watcher.log"), ("--install-update", "installer.log")]
)
def test_helper_exception_logged_before_gui_import(tmp_path, mode, filename):
    probe = """
import os
import sys
from nightreign_overlay import __main__ as entry
from nightreign_overlay.platforms import elevation, windows_game_follow, windows_update
def fail():
    raise OSError("helper failure")
elevation.ensure_administrator = lambda: None
windows_game_follow.watch_game = windows_update.install = fail
os.environ[entry.DATA_DIR_ENV] = sys.argv.pop()
sys.frozen = True
assert entry.main() == 1
assert "nightreign_overlay.app" not in sys.modules
"""
    subprocess.run([sys.executable, "-c", probe, mode, str(tmp_path)], check=True, timeout=15)
    logs = tmp_path / "logs"
    assert "helper failure" in (logs / filename).read_text(encoding="utf-8")
    assert not (logs / "app.log").exists()
