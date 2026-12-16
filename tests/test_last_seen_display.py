"""MD-INFO-07 (A): the «Última vez visto» cell shows the last direct check when the OT was verified
outside the listing. Presentation only; synthetic data, Qt offscreen."""
import tests  # Isolate application data before importing product modules.
from contextlib import closing
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QCheckBox, QMainWindow, QTableWidget, QTableWidgetItem

import db
import ui_qt
from appearance import THEME_PALETTES, contrast_ratio, effective_palette
from config import AppConfig
from tests.test_presence_resolution import PresenceTestCase

CHECK = '2026-03-05T10:30:00'
SEEN = '2026-03-01T08:15:00'
LAST_SEEN = ui_qt.MaximoDesktopWindow.columns.index('Última vez visto')


def stored(ot='1'):
    with closing(db.get_connection()) as conn:
        return conn.execute('SELECT Activo, Ultima_vez_visto, Ultima_comprobacion_estado FROM maximo WHERE OT=?',
                            (ot,)).fetchone()


class QueryTests(PresenceTestCase):
    def flag(self, ot):
        rows = db.fetch_data('', 'OT', None, include_sync=True, include_fault=True, include_detail=True,
                             include_check=True, include_outside=True)
        return {row[2]: row[-1] for row in rows}[ot]

    def test_cases_a_and_b_and_the_ones_that_keep_the_listing_value(self):
        self.insert('1', 'INPRG', active=1, Ultima_comprobacion_estado=CHECK)                           # (a) never listed
        self.insert('2', 'INPRG', active=1, Ultima_vez_visto=SEEN, Ultima_comprobacion_estado=CHECK)    # (b) check after listing
        self.insert('3', 'INPRG', active=1, Ultima_vez_visto=CHECK, Ultima_comprobacion_estado=SEEN)    # listing is newer
        self.insert('4', 'CLOSE', active=0, Ultima_vez_visto=SEEN, Ultima_comprobacion_estado=CHECK)    # closed, listed: normal value
        self.insert('5', 'CLOSE', active=0, Ultima_comprobacion_estado=CHECK)                           # (a) closed, never listed
        self.insert('6', 'INPRG', active=None)                                                          # both NULL
        self.insert('7', 'INPRG', active=1, Ultima_vez_visto=SEEN)                                      # listed, never checked
        self.assertEqual({ot: self.flag(ot) for ot in '1234567'},
                         {'1': 1, '2': 1, '3': 0, '4': 0, '5': 1, '6': 0, '7': 0})

    def test_it_is_the_same_rule_that_queues_the_verified_outside_listing_rows(self):
        self.insert('1', 'INPRG', active=1, Ultima_vez_visto=SEEN, Ultima_comprobacion_estado=CHECK)
        self.insert('2', 'INPRG', active=1, Ultima_vez_visto=CHECK, Ultima_comprobacion_estado=SEEN)
        with closing(db.get_connection()) as conn:
            db._register_observation_functions(conn)
            queued = {ot for ot, in conn.execute(f'SELECT OT FROM maximo WHERE {db._VERIFIED_OUTSIDE_LISTING}')}
        self.assertEqual({ot for ot in '12' if self.flag(ot)}, queued)

    def test_the_stored_data_is_never_changed(self):
        self.insert('1', 'INPRG', active=1, Ultima_comprobacion_estado=CHECK)
        self.insert('2', 'INPRG', active=1, Ultima_vez_visto=SEEN, Ultima_comprobacion_estado=CHECK)
        before = [stored(ot) for ot in '12']
        self.flag('1')
        self.assertEqual([stored(ot) for ot in '12'], before)
        self.assertEqual([row[1] for row in before], [None, SEEN])

    def test_the_default_columns_do_not_change(self):
        self.insert('1', 'INPRG', active=1, Ultima_comprobacion_estado=CHECK)
        rows = db.fetch_data('', 'OT', None, include_sync=True, include_fault=True, include_detail=True, include_check=True)
        self.assertEqual(len(rows[0]), 13)
        self.assertEqual(len(db.fetch_data('', 'OT', None, include_sync=True, include_fault=True, include_detail=True,
                                           include_check=True, include_outside=True)[0]), 14)


class Window(ui_qt.MaximoDesktopWindow):
    def __init__(self):
        QMainWindow.__init__(self)
        self.cfg = AppConfig()
        self.table = QTableWidget(0, len(self.columns), self)
        self.search_edit = Mock(); self.search_edit.text.return_value = ''
        self.search_field = Mock(return_value='OT')
        self.effective_advanced_filters = Mock(return_value={})
        self.tracking_colors_check = QCheckBox()
        self.priority_only_button = Mock(); self.priority_only_button.isChecked.return_value = False
        self._workorder_selector = Mock()
        for name in ('_refresh_priority_button_label', '_apply_priority_filter', '_update_list_summary'):
            setattr(self, name, Mock())


class CellTests(PresenceTestCase):
    def setUp(self):
        super().setUp()
        self.app = QApplication.instance() or QApplication([])
        self.window = Window()
        self.addCleanup(lambda: (self.window.deleteLater(), self.app.processEvents()))

    def cell(self, ot):
        row = next(r for r in range(self.window.table.rowCount()) if self.window.table.item(r, 1).text() == ot)
        return self.window.table.item(row, LAST_SEEN)

    def load(self):
        self.window.refresh_table()

    def test_each_case_in_the_table(self):
        self.insert('1', 'INPRG', active=1, Ultima_comprobacion_estado=CHECK)
        self.insert('2', 'INPRG', active=1, Ultima_vez_visto=SEEN, Ultima_comprobacion_estado=CHECK)
        self.insert('3', 'CLOSE', active=0, Ultima_vez_visto=SEEN, Ultima_comprobacion_estado=CHECK)
        self.insert('4', 'INPRG', active=None)
        self.insert('5', 'INPRG', active=1, Ultima_vez_visto=SEEN)
        self.insert('6', 'CLOSE', active=0, Ultima_comprobacion_estado=CHECK)
        self.load()
        shown = {ot: self.cell(ot).text() for ot in '123456'}
        self.assertEqual(shown, {'1': '05/03/2026 10:30', '2': '05/03/2026 10:30', '3': '01/03/2026 08:15',
                                 '4': '', '5': '01/03/2026 08:15', '6': '05/03/2026 10:30'})
        tooltip = {ot: self.cell(ot).toolTip() for ot in '123456'}
        for ot in '126':
            self.assertEqual(tooltip[ot], 'Comprobada en Maximo, fuera del listado')
            self.assertTrue(self.cell(ot).font().italic())
        for ot in '345':
            self.assertEqual(tooltip[ot], '')
            self.assertFalse(self.cell(ot).font().italic())
        self.assertEqual(self.cell('1').text().count(':'), 1)   # same date format as the column

    def test_the_style_differs_from_a_normal_cell_and_keeps_its_contrast(self):
        self.insert('1', 'INPRG', active=1, Ultima_comprobacion_estado=CHECK)
        self.insert('2', 'INPRG', active=1, Ultima_vez_visto=SEEN)
        for theme in ('light', 'dark'):
            colors = effective_palette(THEME_PALETTES[theme])
            with self.subTest(theme=theme), patch.object(ui_qt, 'ACTIVE_COLORS', colors):
                self.window._table_snapshot = None
                self.load()
                dimmed, normal = self.cell('1'), self.cell('2')
                self.assertNotEqual(dimmed.foreground().color().name(), normal.foreground().color().name())
                self.assertEqual(normal.foreground().color(), QColor(colors['text']))
                for background in (colors['surface'], colors['subtle']):
                    self.assertGreaterEqual(contrast_ratio(dimmed.foreground().color().name(), background), 4.5)

    def test_a_theme_change_restyles_the_cells_without_rebuilding_them(self):
        self.insert('1', 'INPRG', active=1, Ultima_comprobacion_estado=CHECK)
        with patch.object(ui_qt, 'ACTIVE_COLORS', effective_palette(THEME_PALETTES['light'])):
            self.window._table_snapshot = None
            self.load()
            light = self.cell('1').foreground().color().name()
        with patch.object(ui_qt, 'ACTIVE_COLORS', effective_palette(THEME_PALETTES['dark'])):
            self.window._refresh_table_colors()
            dark = self.cell('1').foreground().color().name()
            self.assertNotEqual(light, dark)
            self.assertTrue(self.cell('1').font().italic())
            self.assertEqual(self.cell('1').toolTip(), 'Comprobada en Maximo, fuera del listado')

    def test_the_database_keeps_its_values_after_painting(self):
        self.insert('1', 'INPRG', active=1, Ultima_comprobacion_estado=CHECK)
        self.insert('2', 'INPRG', active=1, Ultima_vez_visto=SEEN, Ultima_comprobacion_estado=CHECK)
        before = [stored(ot) for ot in '12']
        self.load()
        self.assertEqual([stored(ot) for ot in '12'], before)
        self.assertIsNone(before[0][1])


if __name__ == '__main__':
    import unittest
    unittest.main()
