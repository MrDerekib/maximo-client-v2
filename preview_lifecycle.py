"""Close read-only previews immediately while retaining their live Qt thread."""
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication


def cancel_readonly_preview(dialog, worker):
    if worker is None or not worker.isRunning():
        return False
    dialog._preview_closed = True
    worker.stop_requested.set()
    dialog.setAttribute(Qt.WA_DeleteOnClose, False)
    app = QApplication.instance()
    retained = getattr(app, '_md_cancelled_previews', None)
    if retained is None:
        retained = app._md_cancelled_previews = set()
    if dialog not in retained:
        retained.add(dialog)
        # hide() bypasses QDialog.finished. Release managed forms on the GUI
        # thread only after their child thread stops, including the finish race.
        def finished():
            if dialog not in retained:
                return
            retained.remove(dialog)
            if hasattr(dialog, '_release_review'):
                QTimer.singleShot(0, dialog, dialog._release_review)

        worker.finished.connect(finished)
        if not worker.isRunning():
            finished()
    dialog.hide()
    return True
