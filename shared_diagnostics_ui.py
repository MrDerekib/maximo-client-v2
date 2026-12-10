"""Theme-aware client status and manual reports for shared diagnostics."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel,
    QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from rounded_table import RoundedTableFrame
from shared_diagnostics import diagnostics, read_clients


def _local_time(stamp):
    try:
        return datetime.fromisoformat(stamp).astimezone().strftime("%d/%m/%Y %H:%M")
    except (TypeError, ValueError):
        return "—"


class ClientStatusDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.window = parent
        self.folders = {}
        self.clients = []
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels((
            "Equipo", "Usuario", "Versión", "Última señal", "Caché SMB", "Última actualización", "Pendientes",
        ))
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setObjectName("workorderHeader")
        self.table.itemSelectionChanged.connect(self._selection)
        self.setWindowTitle("Estado de los clientes")
        self.resize(1050, 445)
        layout = QVBoxLayout(self)
        layout.addWidget(RoundedTableFrame(self.table, self), 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        buttons = QHBoxLayout()
        self.open_folder = QPushButton("Abrir diagnóstico del cliente")
        self.open_folder.setEnabled(False)
        self.open_folder.clicked.connect(self._open_selected)
        buttons.addWidget(self.open_folder)
        buttons.addStretch()
        self.refresh = QPushButton("Actualizar")
        self.refresh.clicked.connect(self.reload)
        buttons.addWidget(self.refresh)
        close = QPushButton("Cerrar")
        close.clicked.connect(self.close)
        buttons.addWidget(close)
        layout.addLayout(buttons)

    def reload(self):
        if not self.refresh.isEnabled():
            return
        roots = self.window.cfg.shared_cache_root, self.window.cfg.shared_cache_backup
        self.refresh.setEnabled(False)
        self.status.setText("Leyendo diagnóstico compartido…")
        self.window._start_task(lambda: read_clients(roots), self._loaded, self._failed)

    def _loaded(self, result):
        self.refresh.setEnabled(True)
        self.clients, self.folders, accessible = result
        self.table.setRowCount(len(self.clients))
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=15)
        stale_count = 0
        for index, row in enumerate(self.clients):
            stamp = datetime.fromisoformat(row["at"])
            stale = stamp < cutoff
            stale_count += stale
            seen = _local_time(row["at"]) + (" · Sin señal reciente" if stale else "")
            pending = row.get("pending")
            values = (
                row.get("computer"), row.get("user"), row.get("version"), seen,
                row.get("cache"), _local_time(row.get("last_update")),
                f'{pending.get("reconciliation", 0)} revisión · {pending.get("enrichment", 0)} ampliación'
                if isinstance(pending, dict) else None,
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value) if value is not None else "—")
                tip = str(value) if value is not None else ""
                if column == 4:
                    tip = "\n".join(filter(None, (tip, row.get("edge"), row.get("connection"))))
                item.setToolTip(tip)
                self.table.setItem(index, column, item)
        self.table.clearSelection()
        self.table.setCurrentCell(-1, -1)
        self._selection()
        if not accessible:
            summary = "No se puede acceder a las carpetas de diagnóstico."
        elif not self.clients:
            summary = "A la espera de la primera señal de un cliente."
        else:
            recent = len(self.clients) - stale_count
            summary = "1 cliente con señal reciente" if recent == 1 else f"{recent} clientes con señal reciente"
            if stale_count:
                summary += f" · {stale_count} sin señal reciente"
        self.status.setText(summary)

    def _failed(self, _error):
        self.refresh.setEnabled(True)
        self.status.setText("No se pudo leer el diagnóstico compartido.")

    def _selection(self):
        self.open_folder.setEnabled(0 <= self.table.currentRow() < len(self.clients))

    def _open_selected(self):
        index = self.table.currentRow()
        if 0 <= index < len(self.clients):
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.folders[self.clients[index]["client"]])))


class ReportProblemDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.window = parent
        self.images = []
        self.setWindowTitle("Reportar un problema")
        self.resize(555, 330)
        layout = QVBoxLayout(self)
        self.description = QPlainTextEdit()
        self.description.setPlaceholderText("Describe qué estabas haciendo y qué ocurrió.")
        layout.addWidget(self.description, 1)
        self.attachments = QLabel("Sin capturas adjuntas")
        self.attachments.setWordWrap(True)
        layout.addWidget(self.attachments)
        self.status = QLabel("Se compartirán la descripción, las capturas elegidas y el contexto técnico reciente con quienes tengan acceso a las carpetas SMB configuradas.")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        buttons = QHBoxLayout()
        self.attach = QPushButton("Adjuntar capturas")
        self.attach.clicked.connect(self._attach)
        buttons.addWidget(self.attach)
        self.clear = QPushButton("Quitar capturas")
        self.clear.setEnabled(False)
        self.clear.clicked.connect(self._clear)
        buttons.addWidget(self.clear)
        buttons.addStretch()
        cancel = QPushButton("Cancelar")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        self.submit = QPushButton("Enviar informe", objectName="primary")
        self.submit.setEnabled(False)
        self.description.textChanged.connect(
            lambda: self.submit.setEnabled(bool(self.description.toPlainText().strip())))
        self.submit.clicked.connect(self._submit)
        buttons.addWidget(self.submit)
        layout.addLayout(buttons)

    def _attach(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Adjuntar capturas", "", "Imágenes (*.png *.jpg *.jpeg)")
        if paths:
            self.images = paths
            self.clear.setEnabled(True)
            self.attachments.setText("\n".join(Path(path).name for path in paths))

    def _clear(self):
        self.images = []
        self.clear.setEnabled(False)
        self.attachments.setText("Sin capturas adjuntas")

    def _submit(self):
        text = self.description.toPlainText().strip()
        images = tuple(self.images)
        self.submit.setEnabled(False)
        try:
            config = self.window.cfg
            diagnostics.report(text, images, (config.shared_cache_root, config.shared_cache_backup))
        except (OSError, ValueError) as error:
            self.submit.setEnabled(True)
            self.status.setText(str(error))
            return
        self.accept()
        self.window.status.showMessage("Informe guardado. MD lo enviará a la carpeta de diagnóstico.", 8000)
        self.window._sync_shared_diagnostics()
