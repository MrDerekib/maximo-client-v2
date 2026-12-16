"""Warehouse review and progress UI; real transport is enabled through application settings."""
from collections import Counter
from dataclasses import asdict, replace
import json
import logging
import platform
from threading import Event
from uuid import uuid4

from PySide6.QtCore import QEvent, QFileSystemWatcher, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel,
    QProgressBar, QPushButton, QStyle, QTableWidget, QTableWidgetItem, QVBoxLayout, QMessageBox, QLineEdit, QComboBox,
)

from app_paths import LOG_DIR
from rounded_table import RoundedTableFrame
from themed_progress import ThemedProgressBar
from warehouse import ACTIONS, RECEIPT_ACTIONS, STEPS, WarehouseItem, WarehouseResult, freeze_items
from warehouse_diagnostics import log_exception, sanitize
from warehouse_recovery import RecoveryStore, recovery_item, preparation_retry_allowed

STATUS_LABELS = {
    'pending': 'Pendiente', 'running': 'En proceso', 'success': 'Operación verificada',
    'already_done': 'Ya estaba completada',
    'failed': 'Fallida', 'uncertain': 'Pendiente de verificar', 'stopped': 'Sin procesar',
}
STATUS_COLORS = {'already_done': '#15803d', 'success': '#15803d', 'failed': '#dc2626', 'uncertain': '#b45309'}
STATUS_COLORS_DARK = {'already_done': '#4ade80', 'success': '#4ade80', 'failed': '#f87171', 'uncertain': '#fbbf24'}
LOCAL_TRACKING = {'technician_discard':'CLOSE','technician_close':'ISSUE','receive': 'EN TALLER', 'dispatch': 'CLOSE',
                  'receive_sat_internal': 'SAT INT', 'receive_sat_external': 'SAT EXT', 'technician_sat_external': 'SAT EXT'}


def _track_review(dialog, dialogs, *, retry_of=None):
    """One form per request. A retry still sends updates to its original batch."""
    dialogs.append(dialog)

    def release():
        if dialog not in dialogs:
            return
        if getattr(dialog, '_retry_dialogs', None):
            dialog._waiting_for_retries = True
            return
        dialogs.remove(dialog)
        dialog.deleteLater()
        if retry_of is not None and getattr(retry_of, '_waiting_for_retries', False):
            retry_of._release_review()

    dialog._release_review = release
    dialog.finished.connect(release)


class WarehouseThread(QThread):
    progress = Signal(int, object)
    completed = Signal(object)
    failed = Signal(str)
    record_updated = Signal(str, str)
    waiting = Signal(str)

    def __init__(self, items, action, journal_path, parent=None, *, details=None, recoveries=None, previous_results=(), technician_plans=None, technician_retries=None, sat_laboratory='', resume_warehouse=False):
        super().__init__(parent)
        self.items, self.action = items, action
        self.stop_requested = Event()
        self.journal_path = journal_path
        self.details = dict(details or {})
        self.recoveries = recoveries
        self.previous_results = tuple(previous_results)
        self.technician_plans = technician_plans
        self.technician_retries = dict(technician_retries or {})
        self.sat_laboratory = sat_laboratory
        self.resume_warehouse = resume_warehouse

    def run(self):
        try:
            from warehouse_transport import run_live, reverify_pending, FINAL_STATES
            from db import apply_warehouse_status
            from warehouse_diagnostics import WarehouseJournal
            from version import APP_VERSION
            recorded = dict(enumerate(self.previous_results))
            store = RecoveryStore(self.journal_path.parent, origin_report=self.journal_path.stem.removesuffix('-events')+'-result.json')
            self.journal_path.parent.mkdir(parents=True, exist_ok=True)
            with self.journal_path.open('a', encoding='utf-8') as stream:
                journal = WarehouseJournal(stream, self.journal_path.stem.removesuffix('-events'))
                journal({'event':'batch_started','action':self.action,'app_version':APP_VERSION,
                         'python_version':platform.python_version(),'platform':platform.platform(),
                         'item_count':len(self.items),'ots':[item.ot for item in self.items]})
                logging.info('Almacén lote %s: %s, %d OT. Diagnóstico: %s',
                             journal.batch_id,self.action,len(self.items),self.journal_path)
                saved = set()
                def progress(index, result):
                    if result.status in ('success','already_done'):
                        key = (result.operation_id, result.item.ot, result.verified_status)
                        try:
                            if result.verified_status != FINAL_STATES[self.action]:
                                raise RuntimeError('Falta el estado final verificado de Maximo.')
                            if key not in saved:
                                if result.operation_id:
                                    current = store.get(result.item.ot)
                                    if (not current or current['operation_id'] != result.operation_id or
                                            current['action'] != self.action or
                                            current.get('verified_status') != result.verified_status):
                                        raise RuntimeError('La evidencia pendiente ha cambiado; vuelve a abrir la revisión.')
                                    if result.generated_sat_ot and (
                                            current.get('generated_sat_ot')!=result.generated_sat_ot
                                            or current.get('sat_laboratory')!=result.sat_laboratory):
                                        raise RuntimeError('La OT SAT del resultado no coincide con la confirmación guardada.')
                                tracking = LOCAL_TRACKING[self.action]
                                error = None
                                for attempt in range(2):
                                    try:
                                        journal({'event':'local_sync_attempt','ot':result.item.ot,'attempt':attempt+1,
                                                 'operation_id':result.operation_id})
                                        sat_fields=({'generated_sat_ot':result.generated_sat_ot,
                                                     'sat_laboratory':result.sat_laboratory,
                                                     'operation_id':result.operation_id}
                                                    if result.generated_sat_ot else {})
                                        if not apply_warehouse_status(result.item.ot, tracking, **sat_fields):
                                            raise RuntimeError('La OT no existe en la base de datos local.')
                                        error = None; break
                                    except Exception as exc:
                                        error = exc
                                if error is not None: raise error
                                journal({'ot': result.item.ot, 'local_tracking': tracking, 'local_status_saved': True,
                                         'operation_id':result.operation_id})
                                record = store.get(result.item.ot)
                                if record and record['operation_id'] == result.operation_id:
                                    store.update_report(record, replace(result, local_status_saved=True))
                                    store.complete(record)
                                saved.add(key)
                                self.record_updated.emit(result.item.ot, tracking)
                            result = replace(result, local_status_saved=True)
                        except Exception as exc:
                            log_exception('Operación verificada, pero falló la actualización local de %s', result.item.ot)
                            journal({'event':'local_status_error','ot':result.item.ot,'action':self.action,
                                     'error_type':type(exc).__name__,'message':sanitize(str(exc)),
                                     'operation_id':result.operation_id})
                            recovery_label='Revisar y reintentar'
                            result = replace(result, local_status_saved=False, detail=result.detail +
                                f' Verificada en Maximo; pendiente de guardar en la copia local de MD. Usa {recovery_label} para reintentar solo el guardado.')
                    recorded[index] = result
                    self.progress.emit(index, result)
                options = dict(stop=self.stop_requested, journal=journal, recovery_store=store,
                               job_label=('Revisar y reintentar: '
                                          if self.recoveries is not None else '')+ACTIONS[self.action].label,
                               job_waiting=self.waiting.emit, job_cancel_event=self.stop_requested)
                if self.recoveries is None:
                    results = run_live(self.items, self.action, progress=progress, details=self.details,
                                       sat_laboratory=self.sat_laboratory,
                                       technician_plans=self.technician_plans, technician_retries=self.technician_retries, **options)
                else:
                    positions = {item.ot:index for index,item in enumerate(self.items)}
                    if self.resume_warehouse:
                        from warehouse_transport import retry_warehouse
                        recovered = retry_warehouse(self.items, self.action, records=self.recoveries,
                            previous_results=self.previous_results, details=self.details,
                            sat_laboratory=self.sat_laboratory,
                            progress=lambda index,result: progress(positions[result.item.ot],result), **options)
                    else:
                        recovered = reverify_pending(self.recoveries,
                            progress=lambda index,result: progress(positions[result.item.ot],result), **options)
                    results = tuple(recorded.get(index, WarehouseResult(item)) for index,item in enumerate(self.items))
                results = tuple(recorded.get(index, result) for index, result in enumerate(results))
                journal({'event':'batch_finished','action':self.action,'counts':dict(Counter(r.status for r in results)),
                         'stop_requested':self.stop_requested.is_set()})
            self.completed.emit(results)
        except Exception as exc:
            log_exception('Fallo en lote real de almacén')
            self.failed.emit(sanitize(str(exc)))


class WarehouseBatchDialog(QDialog):
    record_updated = Signal(str, str)
    def __init__(self, items, action, open_ot, parent=None, report_folder=None, *, ask_sat_details=False, recovery_only=False):
        super().__init__(parent)
        from warehouse_transport import FINAL_STATES
        if action not in FINAL_STATES:
            raise ValueError('Esta acción de almacén está pendiente de validación.')
        self.items = freeze_items(items)
        self.action, self.open_ot = action, open_ot
        self.results = [WarehouseResult(item) for item in self.items]
        self.batch_id = uuid4().hex
        self.report_folder = report_folder or LOG_DIR / 'almacen-operaciones'
        self.report_path = None
        self._worker = None
        self._has_started = False
        self.recovery_only = recovery_only
        self.sat_laboratory = ''
        self.details_inputs = {}
        owner = 'Técnico' if ACTIONS[action].role == 'technician' else 'Almacén'
        self.setWindowTitle(f'{owner} · {ACTIONS[action].label}')
        self.resize(1000, 650)
        self.setMinimumSize(760, 520)
        layout = QVBoxLayout(self)
        title = QLabel(f'{ACTIONS[action].label} · {len(self.items)} OT')
        title.setObjectName('dialogTitle')
        layout.addWidget(title)
        banner = QLabel('Se ejecutarán operaciones reales con la cuenta de almacén. '
                        'Revisa la acción y las OTs antes de confirmar. Se comprobará su estado en Maximo.')
        if ACTIONS[action].role == 'technician':
            banner.setText('Envío técnico a SAT externo. Se prepararán anomalías, horas e incidencia antes de enrutar. Revisa los datos por OT y confirma antes de ejecutar.')
        if recovery_only and ACTIONS[action].role == 'warehouse':
            banner.setText('Se consultará Maximo y se continuará solo con los pasos seguros, usando los datos originales del intento.')
        elif recovery_only:
            banner.setText('Se comprobará el resultado en Maximo. Si el envío no llegó a intentarse, '
                           'se recuperarán los datos para revisarlos antes de continuar. No se repetirán envíos inciertos.')
        banner.setWordWrap(True)
        banner.setObjectName('filterHint')
        layout.addWidget(banner)
        self.table = QTableWidget(len(self.items), 6)
        self.table.setHorizontalHeaderLabels(('OT', 'Equipo / Nº de serie', 'Estado inicial',
                                             'Paso actual', 'Resultado', 'Información del resultado'))
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSortingEnabled(False)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
        self.table.horizontalHeaderItem(5).setToolTip(
            'Doble clic para ver el resultado completo y copiarlo.')
        self.table.cellClicked.connect(self._open_row)
        self.table.cellDoubleClicked.connect(self._open_result_details)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._result_context_menu)
        self._result_dialogs = []
        for index, item in enumerate(self.items):
            values = (item.ot, f'{item.equipment} · {item.serial}', item.status,
                      'Pendiente', STATUS_LABELS['pending'], '')
            for column, text in enumerate(values):
                cell = QTableWidgetItem(text)
                if column == 0:
                    font = cell.font(); font.setUnderline(True); cell.setFont(font)
                    cell.setToolTip('Abrir esta OT en Edge para revisión manual. No ejecuta ninguna operación.')
                self.table.setItem(index, column, cell)
        self.table_frame = RoundedTableFrame(self.table, self)
        layout.addWidget(self.table_frame, 1)
        if not recovery_only and action == 'receive_sat_internal':
            from warehouse_sat_internal import INTERNAL_SAT_LABS
            self.sat_laboratory_combo = QComboBox()
            self.sat_laboratory_combo.addItem('Elegir laboratorio', '')
            for code, description in INTERNAL_SAT_LABS:
                self.sat_laboratory_combo.addItem(f'{code} · {description}', code)
            layout.addWidget(QLabel('Laboratorio SAT interno'))
            layout.addWidget(self.sat_laboratory_combo)
        else:
            self.sat_laboratory_combo = None
        if not recovery_only and (action == 'receive_sat_internal' or
                                  ask_sat_details and action == 'receive_sat_external'):
            self.table.setColumnCount(7)
            self.table.setHorizontalHeaderItem(6, QTableWidgetItem('Texto del envío SAT (opcional)'))
            details_header = self.table.horizontalHeaderItem(6)
            details_header.setToolTip('Texto opcional que se enviará a Maximo para esta OT.')
            for row, item in enumerate(self.items):
                entry = QLineEdit()
                entry.setPlaceholderText('Indica el motivo del envío SAT para esta OT')
                entry.setToolTip('Texto opcional que se envía a Maximo junto con el envío SAT de esta OT.')
                self.table.setCellWidget(row, 6, entry)
                self.details_inputs[item.ot] = entry
            self.table.horizontalHeader().moveSection(6, 3)
            self.table.setColumnWidth(6, 280)
            self.table.horizontalHeader().setSectionResizeMode(6, QHeaderView.Interactive)
            details_hint = QLabel('El texto es opcional, se aplica a cada OT por separado y se envía a Maximo.')
            details_hint.setWordWrap(True)
            layout.addWidget(details_hint)
        self.current_step = QLabel('Revisa la selección y pulsa «Revisar y ejecutar».')
        self.current_step.setWordWrap(True)
        layout.addWidget(self.current_step)
        self.steps = QLabel(' → '.join(STEPS))
        self.steps.setWordWrap(True)
        layout.addWidget(self.steps)
        self.progress_bar = ThemedProgressBar()
        self.progress_bar.setRange(0, len(self.items))
        self.progress_bar.setFormat('Procesadas %v de %m')
        layout.addWidget(self.progress_bar)
        self.summary = QLabel('Los resultados aparecerán después de verificar cada OT en Maximo.')
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        if not recovery_only and action == 'receive_sat_internal':
            self.sat_laboratory_combo.currentIndexChanged.connect(self._update_confirmation_summary)
        buttons = QHBoxLayout()
        self.start_button = QPushButton('Revisar y reintentar' if recovery_only else
            'Revisar y ejecutar…', objectName='primary')
        self.recheck_button = QPushButton('Revisar y reintentar', objectName='primary')
        self.recheck_button.setEnabled(False)
        self.recheck_button.clicked.connect(self.start_recovery)
        self.recheck_button.hide()
        self.recovery_button = self.recheck_button
        self._retry_dialogs = []
        self._technician_recovery_active = False
        self.stop_button = QPushButton('Abortar')
        self.stop_button.setToolTip('Detiene el lote después de terminar la OT actual; no deshace las OTs ya enviadas.')
        self.stop_button.setEnabled(False)
        self.stop_button.hide()
        self.close_button = QPushButton('Cerrar')
        self.start_button.clicked.connect(self.start_operation)
        self.stop_button.clicked.connect(self.request_stop)
        self.close_button.clicked.connect(self.close)
        buttons.addStretch()
        for button in (self.recheck_button, self.stop_button, self.close_button, self.start_button):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        if recovery_only:
            mute = QPushButton('No avisar al iniciar sobre la selección')
            mute.clicked.connect(self._mute_selected_reminders)
            mute.setEnabled(False)
            self.table.itemSelectionChanged.connect(
                lambda: mute.setEnabled(bool(self.table.selectionModel().selectedRows())))
            layout.addWidget(mute, alignment=Qt.AlignLeft)
        self._sync_table_palette()

    def _mute_selected_reminders(self):
        store = RecoveryStore(self.report_folder)
        selected = {self.items[index.row()].ot for index in self.table.selectionModel().selectedRows()}
        try:
            for record in store.pending():
                if record['item']['ot'] in selected and record['action'] == self.action:
                    store.mute_startup(record)
        except Exception as exc:
            QMessageBox.warning(self, 'Operaciones pendientes', str(exc))
            return
        self.summary.setText('Los intentos seleccionados seguirán disponibles en la revisión manual.')

    def _sync_table_palette(self):
        # The app's stylesheet colors labels, but its tables normally set cell
        # foregrounds explicitly. Follow the label palette for this live report.
        self.current_step.ensurePolished()
        palette = self.table.palette()
        palette.setColor(QPalette.Text, self.current_step.palette().color(QPalette.WindowText))
        self.table.setPalette(palette)
        colors = self._status_colors()
        for row, result in enumerate(self.results):
            if result.status in colors:
                self.table.item(row, 4).setForeground(QColor(colors['uncertain' if result.local_status_saved is False else result.status]))

    def _status_colors(self):
        return (STATUS_COLORS_DARK if self.current_step.palette().color(QPalette.WindowText).lightness() > 128
                else STATUS_COLORS)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.StyleChange, QEvent.PaletteChange) and hasattr(self, 'current_step'):
            QTimer.singleShot(0, self, self._sync_table_palette)

    def is_running(self):
        return self._worker is not None and self._worker.isRunning()

    def start_operation(self):
        if self._has_started or self.is_running():
            return
        if self.recovery_only:
            self.start_recovery()
            return
        if self.action == 'receive_sat_internal':
            self.sat_laboratory = self.sat_laboratory_combo.currentData() or ''
            if not self.sat_laboratory:
                QMessageBox.information(self, 'Laboratorio SAT interno',
                                        'Selecciona el laboratorio SAT interno antes de ejecutar.')
                return
        summary = self._confirmation_text()
        if QMessageBox.question(self, 'Confirmar operación real',
                summary +
                '\n\nSe ejecutará en Maximo. Esta operación puede ser irreversible. ¿Continuar?',
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self._launch_worker()

    def _confirmation_text(self):
        text = f'{ACTIONS[self.action].label}\n\nOTs: ' + ', '.join(i.ot for i in self.items)
        if self.action == 'receive_sat_internal':
            code = self.sat_laboratory_combo.currentData() or 'Sin seleccionar'
            text += f'\n\nLaboratorio SAT interno: {code}'
        return text

    def _update_confirmation_summary(self, *_args):
        if not self._has_started and self.action == 'receive_sat_internal':
            self.summary.setText(self._confirmation_text())

    def _technician_retry_data(self):
        """Only reopen preparations known not to have reached a final route."""
        pending = {r['item']['ot']: r for r in RecoveryStore(self.report_folder).pending()}
        plans = {p.item.ot: p for p in (getattr(self, 'technician_plans', None) or ())}
        items, records = [], []
        for result in self.results:
            if result.status in ('success', 'already_done') and result.local_status_saved is not False:
                continue
            record = pending.get(result.item.ot)
            if record is not None:
                if record['action'] == self.action and preparation_retry_allowed(record):
                    items.append(recovery_item(record))
                    records.append(record)
            elif (result.status in ('failed', 'stopped', 'pending') and not result.operation_id
                  and result.item.ot in plans):
                # The batch stopped before creating an operation record for this OT.
                items.append(result.item)
        return items, records, plans

    def start_preparation_retry(self):
        if self.is_running() or any(dialog.is_running() for dialog in self._retry_dialogs):return
        try:
            items, records, plans = self._technician_retry_data()
            if not items:
                QMessageBox.information(self,'Revisar y reintentar',
                    'No hay preparaciones seguras que continuar. Revisa la información del resultado; '
                    'no se repetirá un envío que ya pudo confirmarse.')
                return
            from technician_sat_ui import TechnicianSatDialog
            selection=getattr(getattr(self.parent(),'cfg',None),'workorder_start_selection',None)
            if records:
                selection=(records[0].get('reviewed_request') or {}).get('anomaly_selection',selection)
            elif plans:
                selection=plans[items[0].ot].anomaly_selection
            dialog=TechnicianSatDialog(items,self.open_ot,self.parent(),
                selection=selection,report_folder=self.report_folder,retry_records=records)
            restored = {r['item']['ot'] for r in records}
            for item in items:
                if item.ot in restored:
                    continue
                plan = plans[item.ot]
                for key in ('duration', 'incident', 'reason'):
                    dialog.inputs[item.ot][key].setText(getattr(plan,key))
            def updated(ot,status):
                self.record_updated.emit(ot,status)
                for index,result in enumerate(self.results):
                    if result.item.ot==ot:
                        self._progress(index,replace(result,status='success',step='Operación verificada',
                            completed_steps=5,verified_status='ISSUE',local_status_saved=True,
                            detail='Reintento revisado y envío verificado en Maximo.'))
                self._completed(tuple(self.results))
            dialog.record_updated.connect(updated)
            _track_review(dialog, self._retry_dialogs, retry_of=self)
            dialog.show()
        except Exception as exc:
            QMessageBox.warning(self,'Revisar y reintentar',str(exc))

    def _recovery_candidates(self):
        records = [r for r in RecoveryStore(self.report_folder).pending()
                   if r['action'] == self.action and r['item']['ot'] in {i.ot for i in self.items}]
        candidates = []
        for record in records:
            previous = next((result for result in self.results
                             if result.item.ot == record['item']['ot']), None)
            if (previous is None or previous.status in ('pending', 'failed', 'uncertain', 'stopped')
                    or previous.local_status_saved is False):
                candidates.append(record)
        return candidates

    def _has_recovery_candidates(self):
        return bool(self._recovery_candidates() or any(
            r.status in ('failed','uncertain','stopped') or r.local_status_saved is False for r in self.results))

    def start_recovery(self, *, confirmed=False):
        if self.is_running():
            return
        if ACTIONS[self.action].role != 'warehouse':
            if any(dialog.is_running() or dialog.isVisible() for dialog in self._retry_dialogs):
                for dialog in self._retry_dialogs:
                    if dialog.isVisible():
                        dialog.raise_();dialog.activateWindow()
                return
            try:
                records = self._recovery_candidates()
                if records:
                    self._technician_recovery_active = True
                    self._launch_worker(records)
                else:
                    self.start_preparation_retry()
            except Exception as exc:
                self._technician_recovery_active = False
                QMessageBox.warning(self, 'Revisar y reintentar', str(exc))
            return
        try:
            records = self._recovery_candidates()
            available = self._has_recovery_candidates()
        except Exception as exc:
            QMessageBox.warning(self, 'Revisar y reintentar', str(exc))
            return
        if not available:
            QMessageBox.information(self, 'Revisar y reintentar',
                                    'No hay operaciones pendientes elegibles para este lote.')
            return
        if not confirmed:
            ots=[r.item.ot for r in self.results if r.status not in ('success','already_done')
                 or r.local_status_saved is False]
            answer = QMessageBox.question(self, 'Revisar y reintentar',
                'OTs: '+', '.join(ots)+'\n\nSe consultará Maximo y se continuará solo con los pasos seguros, '
                'usando los datos originales. Las OTs completadas no se repetirán. ¿Continuar?',
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
        self._launch_worker(records, resume_warehouse=True)

    def _launch_worker(self, recoveries=None, *, resume_warehouse=False):
        lock = getattr(self.parent(), 'update_lock', None)
        if lock is not None and not lock.acquire(False):
            self._technician_recovery_active = False
            QMessageBox.information(self, 'Almacén', 'Hay otra tarea de Maximo en curso. Inténtalo al terminar.')
            return
        self._has_started = True
        self._stop_requested_by_user = False
        self.start_button.setEnabled(False)
        self.start_button.hide()
        self.recheck_button.setEnabled(False)
        self.recheck_button.hide()
        self.close_button.hide()
        details = {ot: entry.text().strip() for ot, entry in self.details_inputs.items()}
        for entry in self.details_inputs.values():
            entry.setEnabled(False)
        if self.sat_laboratory_combo is not None:
            self.sat_laboratory_combo.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.stop_button.show()
        journal_id = self.batch_id if recoveries is None else self.batch_id+'-recheck-'+uuid4().hex
        self._worker = WarehouseThread(self.items, self.action,
            self.report_folder / f'{journal_id}-events.jsonl', self, details=details,
            recoveries=recoveries, previous_results=self.results if recoveries is not None else (),
            technician_plans=getattr(self, "technician_plans", None),
            technician_retries=getattr(self, "technician_retries", None),
            sat_laboratory=self.sat_laboratory,
            resume_warehouse=resume_warehouse)
        self._worker.progress.connect(self._progress)
        self._worker.waiting.connect(self.current_step.setText)
        self._worker.record_updated.connect(self.record_updated)
        self._worker.completed.connect(self._completed)
        self._worker.failed.connect(self._failed)
        if lock is not None:
            self._worker.finished.connect(lock.release)
        self._worker.finished.connect(self._on_worker_finished)
        self._worker.start()

    def request_stop(self):
        if self.is_running():
            self._stop_requested_by_user = True
            self._worker.stop_requested.set()
            self.stop_button.setEnabled(False)
            self.current_step.setText('Se detendrá después de terminar la OT actual.')

    def _on_worker_finished(self):
        self.stop_button.setEnabled(False)
        if self.is_running():
            return
        self.stop_button.hide()
        self.close_button.show()
        if not self.isVisible() or getattr(self,'_stop_requested_by_user',False):
            self._technician_recovery_active = False
            return
        if self._technician_recovery_active:
            self._technician_recovery_active = False
            try:
                items, _records, _plans = self._technician_retry_data()
                if items:
                    self.start_preparation_retry()
            except Exception as exc:
                QMessageBox.warning(self, 'Revisar y reintentar', str(exc))
            return
        failed=[r for r in self.results if r.status in ('failed','uncertain') or r.local_status_saved is False]
        if not failed:
            return
        prompt=QMessageBox(self)
        prompt.setWindowTitle('Operación interrumpida')
        prompt.setIcon(QMessageBox.Warning)
        prompt.setTextFormat(Qt.PlainText)
        prompt.setText(f'{len(failed)} OT necesitan revisión.')
        explanation='\n\n'.join(f'OT {r.item.ot} · Paso: {r.step}\nMotivo: {r.detail}' for r in failed)
        prompt.setInformativeText(explanation[:1800]+'\n\nSe comprobará Maximo y se continuará solo lo seguro, '
                                  'sin repetir confirmaciones finales que ya pudieron enviarse.')
        prompt.setDetailedText(explanation)
        retry=prompt.addButton('Revisar y reintentar',QMessageBox.ActionRole)
        dismiss=prompt.addButton('Cerrar aviso',QMessageBox.RejectRole)
        prompt.setDefaultButton(dismiss)
        prompt.exec()
        prompt.deleteLater()
        if prompt.clickedButton() is retry:
            self.start_recovery(confirmed=True)

    def _progress(self, index, result):
        self.results[index] = result
        self.table.item(index, 3).setText(result.step)
        outcome = self.table.item(index, 4)
        outcome.setText('Verificada; guardado pendiente' if result.local_status_saved is False else STATUS_LABELS[result.status])
        if result.status in STATUS_COLORS:
            outcome.setForeground(QColor(self._status_colors()['uncertain' if result.local_status_saved is False else result.status]))
            icon = {'success': QStyle.SP_DialogApplyButton, 'already_done': QStyle.SP_DialogApplyButton, 'failed': QStyle.SP_DialogCancelButton,
                    'uncertain': QStyle.SP_MessageBoxWarning}[result.status]
            outcome.setIcon(self.style().standardIcon(icon))
        detail = result.detail
        if getattr(result, 'generated_sat_ot', '') and result.generated_sat_ot not in detail:
            detail = f'OT generada: {result.generated_sat_ot}' + (f' · {detail}' if detail else '')
        self.table.item(index, 5).setText(detail)
        self.table.item(index, 5).setToolTip(detail+'\n\nDoble clic para ver el resultado completo y copiarlo.')
        processed = sum(r.status in ('success', 'already_done', 'failed', 'uncertain') for r in self.results)
        self.progress_bar.setValue(processed)
        if result.status == 'running':
            self.current_step.setText(f'OT {result.item.ot} · {result.step}')
            self.steps.setText(' → '.join(('✓ ' if i < result.completed_steps else '') + step
                                          for i, step in enumerate(STEPS)))

    def _completed(self, results):
        self.results = list(results)
        counts = Counter(result.status for result in results)
        outstanding = sum(r.status not in ('success', 'already_done') or r.local_status_saved is False
                          for r in results)
        self.current_step.setText(f'{outstanding} OT pendientes de resolver. Revisa el resultado y pulsa «Revisar y reintentar».'
                                 if outstanding else 'Proceso finalizado. Todas las OTs están verificadas y guardadas en MD.')
        count=results[0].completed_steps if len(results)==1 else 0
        self.steps.setText(' → '.join(('✓ ' if i<count else '')+step for i,step in enumerate(STEPS)))
        local_pending = sum(r.local_status_saved is False for r in results)
        self.summary.setText(f'{counts["success"]} verificadas · {counts["already_done"]} ya completadas · {counts["failed"]} fallidas · '
                             f'{counts["uncertain"]} pendientes de verificar · {local_pending} guardados pendientes · {counts["stopped"]} sin procesar.')
        self.stop_button.setEnabled(False)
        self.start_button.hide()
        self.stop_button.hide()
        self.close_button.show()
        try:
            available=self._has_recovery_candidates()
        except Exception:
            available=bool(outstanding)
            log_exception('No se pudo comprobar la recuperación del lote')
        self.recheck_button.setEnabled(available)
        self.recheck_button.setVisible(available)
        self.report_path = self.report_folder / f'{self.batch_id}-result.json'
        diagnostic = self._worker.journal_path if self._worker is not None else self.report_folder / (self.batch_id+'-events.jsonl')
        self.summary.setToolTip(f'Reporte: {self.report_path}\nDiagnóstico: {diagnostic}')
        try:
            self.report_folder.mkdir(parents=True, exist_ok=True)
            self.report_path.write_text(json.dumps({'simulation': False, 'batch_id': self.batch_id,
                'action': self.action, 'results': [asdict(r) for r in results]},
                ensure_ascii=False, indent=2), encoding='utf-8')
        except OSError:
            log_exception('No se pudo guardar el reporte de almacén')
            self.summary.setText(self.summary.text() + ' No se pudo guardar el reporte.')

    def _failed(self, message):
        # Preserve confirmed results if an unexpected worker failure interrupts a batch.
        for index, result in enumerate(self.results):
            if result.status == 'running':
                self._progress(index, replace(result, status='uncertain', detail=message))
            elif result.status == 'pending':
                self._progress(index, replace(result, status='stopped', detail='No procesada: proceso interrumpido.'))
        self._completed(tuple(self.results))
        self.current_step.setText(f'Proceso interrumpido: {message}')

    def _open_row(self, row, column):
        if column == 0:
            self.open_ot(self.items[row].ot)

    def _result_text(self, row):
        result = self.results[row]
        fields = [
            ('OT original', result.item.ot),
            ('Acción', ACTIONS[self.action].label),
            ('Paso', result.step),
            ('Resultado', STATUS_LABELS.get(result.status, result.status)),
            ('Laboratorio SAT', getattr(result, 'sat_laboratory', '') or self.sat_laboratory),
            ('OT SAT generada', getattr(result, 'generated_sat_ot', '')),
            ('Información', result.detail),
        ]
        return '\n'.join(f'{label}: {value}' for label, value in fields if value)

    def _show_result_details(self, row):
        from result_details import ResultDetailsDialog
        result = self.results[row]
        sat_ot = getattr(result, 'generated_sat_ot', '') or ''
        dialog = ResultDetailsDialog(
            f'Resultado · OT {result.item.ot}', self._result_text(row),
            sat_ot=sat_ot, parent=self)
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        self._result_dialogs.append(dialog)
        dialog.finished.connect(lambda _code, child=dialog: self._result_dialogs.remove(child)
                                if child in self._result_dialogs else None)
        dialog.show()

    def _open_result_details(self, row, column):
        if column == 5:
            self._show_result_details(row)

    def _result_context_menu(self, position):
        index = self.table.indexAt(position)
        if not index.isValid() or index.column() != 5:
            return
        row = index.row()
        menu = QMenu(self.table)
        menu.addAction('Ver resultado completo', lambda: self._show_result_details(row))
        menu.addAction('Copiar información del resultado',
                       lambda: self._copy_result_text(row))
        sat_ot = getattr(self.results[row], 'generated_sat_ot', '') or ''
        if sat_ot:
            menu.addAction('Copiar OT SAT', lambda: self._copy_text(sat_ot))
        menu.exec(self.table.viewport().mapToGlobal(position))

    def _copy_result_text(self, row):
        self._copy_text(self._result_text(row))

    @staticmethod
    def _copy_text(text):
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setText(str(text))

    def closeEvent(self, event):
        if self.is_running():
            self.request_stop()
            event.ignore()
            return
        super().closeEvent(event)

    def reject(self):
        if self.is_running():
            self.request_stop()
            return
        super().reject()


class WarehouseWindowMixin:
    """Small integration surface so warehouse work can be discarded independently."""
    def warehouse_items(self):
        table = self.table
        from workorder_selection import action_rows
        rows = action_rows(table)
        def text(row, column):
            cell = table.item(row, column)
            return cell.text().strip() if cell else ''
        return freeze_items(WarehouseItem(text(row, 1), text(row, 2), text(row, 3),
                                          text(row, 7), text(row, 5))
                            for row in rows if not table.isRowHidden(row))

    def add_role_action_menus(self,menu):
        technical_close=getattr(self.cfg,'workorder_close_enabled',False)
        technical_sat=getattr(self.cfg,'technician_sat_enabled',False)
        warehouse=getattr(self.cfg,'warehouse_enabled',False)
        if not (technical_close or technical_sat or warehouse):return
        if menu.actions():menu.addSeparator()
        if technical_close or technical_sat:
            technical=menu.addMenu('Técnico')
            if technical_close:self.add_repair_completion_action(technical)
            if technical_sat:self.add_technician_sat_action(technical)
        if warehouse:
            self.add_warehouse_actions(menu.addMenu('Almacén'))

    def add_warehouse_actions(self, menu):
        if not getattr(self.cfg, 'warehouse_enabled', False):
            return
        items = self.warehouse_items()
        if menu.actions():menu.addSeparator()
        from warehouse_transport import FINAL_STATES
        receipt = menu.addMenu(f'Dar entrada · {len(items)} OT')
        for action in RECEIPT_ACTIONS:
            label = ACTIONS[action].label + ('…' if action in FINAL_STATES else ' · pendiente de validar')
            entry = receipt.addAction(label, lambda checked=False, a=action, selection=items:
                                      self.open_warehouse_batch(selection, a))
            entry.setEnabled(action in FINAL_STATES)
        menu.addAction(f'{ACTIONS["dispatch"].label} · {len(items)} OT…',
                       lambda checked=False, selection=items: self.open_warehouse_batch(selection, 'dispatch'))

    def open_warehouse_batch(self, items, action):
        if not getattr(self.cfg, 'warehouse_enabled', False) or getattr(self, '_closing', False):
            return
        dialogs = getattr(self, '_warehouse_dialogs', [])
        active = next((dialog for dialog in dialogs if dialog.is_running() and not getattr(dialog,'_preview_closed',False)), None)
        if active is not None:
            active.show(); active.raise_(); active.activateWindow()
            return
        from warehouse_transport import FINAL_STATES
        if action not in FINAL_STATES:
            return
        dialog = WarehouseBatchDialog(items, action, self.open_ot_number, self,
            report_folder=LOG_DIR / 'almacen-operaciones',
            ask_sat_details=getattr(self.cfg, 'warehouse_ask_sat_details', False))
        if hasattr(self, 'warehouse_row_updated'):
            dialog.record_updated.connect(self.warehouse_row_updated)
        self._warehouse_dialogs = dialogs
        _track_review(dialog, dialogs)
        dialog.show()

    def warehouse_is_running(self):
        return any(dialog.is_running() for dialog in getattr(self, '_warehouse_dialogs', []))

    def _operation_allowed(self, action):
        flag = 'workorder_close_enabled' if action in ('technician_discard','technician_close') else 'technician_sat_enabled' if ACTIONS[action].role == 'technician' else 'warehouse_enabled'
        return bool(getattr(self.cfg, flag, False))

    def _pending_operations(self):
        return [record for record in RecoveryStore().pending() if self._operation_allowed(record['action'])]

    def _setup_operations_monitor(self):
        self._operations_watcher = QFileSystemWatcher(self)
        self._operations_timer = QTimer(self)
        self._operations_timer.setSingleShot(True)
        self._operations_timer.setInterval(250)
        self._operations_timer.timeout.connect(self._refresh_operations)
        self._operations_watcher.directoryChanged.connect(lambda _: self._operations_timer.start())
        store = RecoveryStore()
        try:
            store.folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            log_exception('No se pudo preparar la carpeta de operaciones')
        self._refresh_operations()

    def _refresh_operations(self):
        if getattr(self, '_closing', False):
            return
        watcher = getattr(self, '_operations_watcher', None)
        if watcher is None:
            return
        store = RecoveryStore()
        watched = set(watcher.directories())
        for path in (store.folder.parent, store.folder, store.folder.parent / 'resueltas'):
            if str(path) not in watched and path.is_dir():
                watcher.addPath(str(path))
        try:
            count = len(self._pending_operations())
        except (OSError, ValueError, RuntimeError):
            log_exception('No se pudo contar las operaciones pendientes')
            count = 0
        label = '1 pendiente' if count == 1 else f'{count} pendientes'
        self.operations_button.setText(f'Operaciones · {label}' if count else 'Operaciones')
        dialog = getattr(self, '_operations_dialog', None)
        if dialog is not None and dialog.isVisible():
            dialog.reload()

    def open_warehouse_recovery(self):
        if getattr(self, '_closing', False):
            return
        from operations_history import OperationsDialog

        if getattr(self, '_operations_dialog', None) is None:
            self._operations_dialog = OperationsDialog(
                self, RecoveryStore(), self._retry_operation,
                self._mute_operation_reminder, self._pending_operations,
            )
        dialog = self._operations_dialog
        dialog.reload()
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _selected_pending_operation(self, ot, operation_id):
        record = RecoveryStore().get(ot)
        if record and record['operation_id'] == operation_id and self._operation_allowed(record['action']):
            return record
        raise RuntimeError('La operación ya se resolvió o cambió. Actualiza el historial.')

    def _mute_operation_reminder(self, ot, operation_id):
        try:
            record = self._selected_pending_operation(ot, operation_id)
            RecoveryStore().mute_startup(record)
        except (OSError, RuntimeError, ValueError) as exc:
            QMessageBox.warning(self._operations_dialog, 'Operaciones', str(exc))
        self._refresh_operations()

    def _retry_operation(self, ot, operation_id):
        if getattr(self, '_closing', False):
            return
        try:
            record = self._selected_pending_operation(ot, operation_id)
        except (OSError, RuntimeError, ValueError) as exc:
            QMessageBox.information(self._operations_dialog, 'Operaciones', str(exc))
            self._refresh_operations()
            return
        dialogs = getattr(self, '_warehouse_dialogs', [])
        if any(dialog.is_running() for dialog in dialogs):
            QMessageBox.information(self._operations_dialog, 'Operaciones', 'Espera a que termine la operación activa.')
            return
        item = recovery_item(record)
        action = record['action']
        if action in ('technician_close', 'technician_discard'):
            from technician_repair_ui import RepairDialog
            dialog = RepairDialog(item, self.cfg.workorder_start_selection, self, autoload=False,
                                  default_action='discard' if action == 'technician_discard' else 'close')
            dialog.print_requested.connect(lambda number: self.open_repair_report(
                number, 'print', verified_repair=dialog._verified))
            dialog.repair_verified.connect(self.workorder_closed.emit)
            self._warehouse_dialogs = dialogs
            _track_review(dialog, dialogs)
            dialog.open_saved_recovery(record)
            return
        dialog = WarehouseBatchDialog([item], action, self.open_ot_number, self, recovery_only=True)
        dialog.record_updated.connect(self.warehouse_row_updated)
        self._warehouse_dialogs = dialogs
        _track_review(dialog, dialogs)
        dialog.show()
        dialog.start_recovery()

    def offer_warehouse_recovery(self):
        self._check_closed_recoveries()

    def _check_closed_recoveries(self):
        if getattr(self, '_closing', False) or getattr(self, '_checking_closed_recoveries', False):
            return
        if not any(self._operation_allowed(action) for action in ACTIONS):
            return
        store = RecoveryStore()
        try:
            candidates = [
                record for record in store.pending()
                if record['action'] in ('technician_close', 'technician_discard')
                and self._operation_allowed(record['action']) and record['phase'] != 'verified'
            ]
        except Exception:
            log_exception('No se pudo leer la recuperación pendiente')
            candidates = []

        def done(resolved):
            self._checking_closed_recoveries = False
            if getattr(self, '_closing', False):
                return
            for ot in resolved:
                self.warehouse_row_updated(ot, 'CLOSE')
            self._refresh_operations()
            self._show_pending_reminder(store)

        if candidates:
            from config import credentials_configured
            if credentials_configured():
                from warehouse_transport import reconcile_closed_repairs
                self._checking_closed_recoveries = True
                self._start_task(
                    lambda: reconcile_closed_repairs(candidates, store),
                    done, failed=lambda error: done([]), coordinated=True)
                return
        done([])

    def _show_pending_reminder(self, store):
        try:
            records = [record for record in store.pending()
                       if self._operation_allowed(record['action']) and not record.get('mute_startup')]
        except Exception:
            log_exception('No se pudo consultar la recuperación de almacén')
            return
        if not records:
            return
        prompt = QMessageBox(self)
        prompt.setWindowTitle('Operaciones pendientes')
        prompt.setText(f'Quedan {len(records)} operaciones pendientes de verificar o guardar.')
        review = prompt.addButton('Revisar', QMessageBox.AcceptRole)
        later = prompt.addButton('Más tarde', QMessageBox.RejectRole)
        mute = prompt.addButton('No volver a avisar de estas', QMessageBox.ActionRole)
        prompt.setDefaultButton(later)
        prompt.exec()
        prompt.deleteLater()
        if prompt.clickedButton() is review:
            self.open_warehouse_recovery()
        elif prompt.clickedButton() is mute:
            try:
                for record in records:
                    store.mute_startup(record)
            except Exception as exc:
                QMessageBox.warning(self, 'Operaciones pendientes', str(exc))

    def add_technician_sat_action(self, menu):
        if not getattr(self.cfg, 'technician_sat_enabled', False):
            return
        items = self.warehouse_items()
        if menu.actions():menu.addSeparator()
        menu.addAction(f'Enviar a SAT Externo · Técnico · {len(items)} OT…',
                       lambda checked=False, selection=items: self.open_technician_sat_batch(selection))

    def add_repair_completion_action(self, menu):
        items=self.warehouse_items()
        for label,action,hint in (
            ('Declarar irreparable · Técnico…','discard','Desecha el equipo tras revisar Registro, duración y fechas.'),
            ('Dar salida · Técnico…','close','Finaliza la reparación y la deja pendiente de salida de almacén (ISSUE).')):
            entry=menu.addAction(label,lambda checked=False,a=action:self.open_repair_completion(items[0],a))
            entry.setEnabled(len(items)==1)
            entry.setToolTip(hint)

    def open_repair_completion(self,item,default_action='discard'):
        if not getattr(self.cfg,'workorder_close_enabled',False) or getattr(self,'_closing',False):return
        dialogs=getattr(self,'_warehouse_dialogs',[])
        active=next((d for d in dialogs if d.is_running() and not getattr(d,'_preview_closed',False)),None)
        if active:active.show();active.raise_();return
        from technician_repair_ui import RepairDialog
        dialog=RepairDialog(item,self.cfg.workorder_start_selection,self,default_action=default_action)
        dialog.print_requested.connect(lambda ot:self.open_repair_report(
            ot,'print',verified_repair=dialog._verified))
        dialog.repair_verified.connect(self.workorder_closed.emit)
        self._warehouse_dialogs = dialogs
        _track_review(dialog, dialogs)
        dialog.show()

    def open_technician_sat_batch(self, items):
        if not getattr(self.cfg, 'technician_sat_enabled', False) or getattr(self, '_closing', False):
            return
        dialogs = getattr(self, '_warehouse_dialogs', [])
        active = next((d for d in dialogs if d.is_running() and not getattr(d,'_preview_closed',False)), None)
        if active:
            active.show(); active.raise_(); active.activateWindow(); return
        from technician_sat_ui import TechnicianSatDialog
        dialog = TechnicianSatDialog(items, self.open_ot_number, self,
            selection=self.cfg.workorder_start_selection)
        if hasattr(self, 'warehouse_row_updated'):
            dialog.record_updated.connect(self.warehouse_row_updated)
        self._warehouse_dialogs = dialogs
        _track_review(dialog, dialogs)
        dialog.show()
