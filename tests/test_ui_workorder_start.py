"""The UI keeps opening and starting as separate, opt-in actions."""
import tests  # Isolate application data before importing product modules.
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import db
from config import AppConfig
from tests.test_support import temporary_directory
from tests.test_ui_app_updates import QApplication, MaximoDesktopWindow
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QMainWindow, QTableWidgetItem
from failure_catalog import default_selection


def settings_window():
    class SettingsWindow(MaximoDesktopWindow):
        def __init__(self):
            QMainWindow.__init__(self)
            self.cfg = AppConfig()
            self.status = Mock()
            self.shared_cache_bar_label = QLabel(self)
            self._shared_replica_sync_paths = None
            for name in ('schedule_auto_update', '_refresh_auto_update_summary', '_refresh_app_update_block',
                         '_refresh_information_summary',
                         '_update_information_controls', '_refresh_priorities', 'refresh_table'):
                setattr(self, name, Mock())
            self.setCentralWidget(self._build_settings_page())
            self._load_config()
    return SettingsWindow()


def window(enabled=True):
    return SimpleNamespace(
        _closing=False, cfg=AppConfig(workorder_start_enabled=enabled),
        _credentials_ready=Mock(return_value=True),
        status=Mock(), _start_task=Mock(), _workorder_started=Mock(),
        workorder_started=SimpleNamespace(emit=Mock()), ot_sessions=[],
        workorder_closed=SimpleNamespace(emit=Mock()),
    )


class WorkorderStartUiTests(TestCase):
    def test_settings_load_and_save_the_opt_in_control(self):
        app = QApplication.instance() or QApplication([])
        ui = settings_window()
        try:
            self.assertFalse(ui.workorder_start_check.isChecked())
            self.assertFalse(ui.workorder_close_check.isChecked())
            self.assertFalse(ui.settings_dirty())
            ui.workorder_start_check.setChecked(True)
            ui.workorder_close_check.setChecked(True)
            self.assertTrue(ui.settings_dirty())
            with patch('ui_qt.save_config') as save:
                ui.save_settings(show_feedback=False)
            self.assertTrue(save.call_args.args[0].workorder_start_enabled)
            self.assertTrue(save.call_args.args[0].workorder_close_enabled)
            self.assertFalse(ui.settings_dirty())
        finally:
            ui.deleteLater()
            app.processEvents()

    def test_settings_saves_only_start_mode_without_losing_the_default_combination(self):
        app = QApplication.instance() or QApplication([])
        ui = settings_window()
        try:
            ui.workorder_start_check.setChecked(True)
            ui.workorder_start_mode_combo.setCurrentIndex(ui.workorder_start_mode_combo.findData('only'))
            with patch('ui_qt.save_config') as save:
                self.assertTrue(ui.save_settings(show_feedback=False))
            self.assertEqual(save.call_args.args[0].workorder_start_mode, 'only')
            self.assertEqual(save.call_args.args[0].workorder_start_selection, default_selection())
            self.assertFalse(ui.settings_dirty())
        finally:
            ui.deleteLater()
            app.processEvents()

    def test_incomplete_configured_path_cannot_save_or_replace_previous_config(self):
        app = QApplication.instance() or QApplication([])
        ui = settings_window()
        try:
            ui.workorder_start_check.setChecked(True)
            ui.workorder_failure_picker.class_combo.setCurrentIndex(
                ui.workorder_failure_picker.class_combo.findData('TRANSPORTES|LG-01'))
            with patch('ui_qt.save_config') as save, patch('ui_qt.QMessageBox.warning') as warning:
                self.assertFalse(ui.save_settings(show_feedback=False))
            save.assert_not_called()
            warning.assert_called_once()
            self.assertFalse(ui.cfg.workorder_start_enabled)
            self.assertEqual(ui.cfg.workorder_start_selection, default_selection())
        finally:
            ui.deleteLater()
            app.processEvents()

    def test_open_only_keeps_its_visible_browser_without_starting(self):
        ui = window()
        with patch('ui_qt.open_ot') as open_ot:
            MaximoDesktopWindow.open_ot_number(ui, '4314531')
            ui._start_task.call_args.args[0]()
        self.assertFalse(open_ot.call_args.kwargs['headless'])
        self.assertNotIn('start_workflow', open_ot.call_args.kwargs)

    def test_desktop_context_menu_only_opens_workorders_and_does_not_start_them(self):
        ui = window()
        ui.table = Mock()
        ui._workorder_selector = Mock()
        ui.table.indexAt.return_value.row.return_value = 0
        ui.table.indexAt.return_value.column.return_value = 1
        presence = QTableWidgetItem('Inactiva')
        presence.setData(Qt.UserRole + 2, 0)
        tracking = QTableWidgetItem('APPR')
        ui.table.item.side_effect = lambda row, col: tracking if col == 7 else presence
        ui.selected_ot = Mock(return_value='4314531')
        ui.add_role_action_menus = Mock()
        menu = Mock()
        with temporary_directory() as folder, \
                patch.object(db, 'get_connection', side_effect=lambda: sqlite3.connect(Path(folder) / 'menu.db')), \
                patch('ui_qt.QMenu', return_value=menu), patch('ui_qt.get_internal_sat_orders', return_value=[]):
            db.init_db()
            MaximoDesktopWindow.show_context_menu(ui, Mock())
        labels = [call.args[0] for call in menu.addAction.call_args_list]
        ui.add_role_action_menus.assert_called_once_with(menu)
        ui._start_task.assert_not_called()
        self.assertIn('Abrir OT en Maximo',labels)
        self.assertNotIn('Eliminar registro local…', labels)
        self.assertNotIn('Iniciar OT',labels)
        self.assertNotIn('Cerrar OT',labels)
        self.assertFalse(hasattr(MaximoDesktopWindow,'start_ot_number'))
