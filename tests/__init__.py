"""Tests always use disposable application data, never installed/dev profiles."""
import atexit
import os
from pathlib import Path
import shutil
import sys
import tempfile
from uuid import uuid4

if 'app_paths' in sys.modules:
    raise RuntimeError('Import tests before app modules to isolate persistent data.')

TEST_DATA_ROOT = Path(tempfile.gettempdir()) / ('maximo-suite-' + uuid4().hex)
TEST_DATA_ROOT.mkdir()
os.environ['LOCALAPPDATA'] = str(TEST_DATA_ROOT)
os.environ['MAXIMO_DESKTOP_DEV'] = '1'
os.environ['MAXIMO_DESKTOP_WAREHOUSE_DEV'] = '1'
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
atexit.register(shutil.rmtree, TEST_DATA_ROOT, ignore_errors=True)


def _release_new_windows(before):
    """Destroy the top-level widgets a test left behind.

    `deleteLater()` followed by `processEvents()` never runs the deferred deletion outside an event
    loop, so every window of every test stayed alive and each global stylesheet change repolished
    all of them (a theme switch went from about 1 s to over 30 s after a few modules)."""
    widgets = sys.modules.get('PySide6.QtWidgets')
    if widgets is None:
        return
    app = widgets.QApplication.instance()
    if app is None:
        return
    from PySide6.QtCore import QCoreApplication, QEvent
    import shiboken6
    for widget in app.topLevelWidgets():
        if widget not in before and shiboken6.isValid(widget):
            widget.hide()
            widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def _install_window_release():
    import unittest
    original = unittest.TestCase.run

    def run(self, result=None):
        widgets = sys.modules.get('PySide6.QtWidgets')
        app = widgets.QApplication.instance() if widgets else None
        before = set(app.topLevelWidgets()) if app else set()
        try:
            return original(self, result)
        finally:
            _release_new_windows(before)

    unittest.TestCase.run = run


_install_window_release()
