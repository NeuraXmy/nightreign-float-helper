"""Keep offscreen Qt window handles out of native macOS code."""

import sys

import pytest


@pytest.fixture(autouse=True)
def _offscreen_title_bar(qapp, monkeypatch):
    if sys.platform == "darwin" and qapp.platformName() == "offscreen":
        # Offscreen IDs are not NSView pointers. Never pass them to PyObjC.
        from qframelesswindow.mac import MacFramelessWindow

        monkeypatch.setattr(MacFramelessWindow, "updateFrameless", lambda self: None)
        monkeypatch.setattr(MacFramelessWindow, "_updateSystemTitleBar", lambda self: None)
        monkeypatch.setattr(MacFramelessWindow, "setSystemTitleBarButtonVisible", lambda *args: None)
