"""Reusable, copyable viewer for complete operation result details."""
from PySide6.QtWidgets import QDialog, QHBoxLayout, QPlainTextEdit, QPushButton, QVBoxLayout


class ResultDetailsDialog(QDialog):
    def __init__(self, title, text, *, sat_ot='', parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(720, 520)
        layout = QVBoxLayout(self)
        self.viewer = QPlainTextEdit()
        self.viewer.setReadOnly(True)
        self.viewer.setPlainText(str(text or ''))
        layout.addWidget(self.viewer, 1)
        buttons = QHBoxLayout()
        copy_info = QPushButton('Copiar información')
        copy_info.clicked.connect(self._copy_information)
        buttons.addWidget(copy_info)
        self.copy_ot_button = QPushButton('Copiar OT SAT')
        self.copy_ot_button.setVisible(bool(sat_ot))
        self.copy_ot_button.clicked.connect(lambda: self._copy_text(sat_ot))
        buttons.addWidget(self.copy_ot_button)
        close_button = QPushButton('Cerrar')
        close_button.clicked.connect(self.close)
        buttons.addWidget(close_button)
        layout.addLayout(buttons)

    def _copy_text(self, text):
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setText(str(text))

    def _copy_information(self):
        self._copy_text(self.viewer.toPlainText())
