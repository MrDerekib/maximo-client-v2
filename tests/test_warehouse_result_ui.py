import tests  # Isolate application data before importing product modules.
from unittest import TestCase
from unittest.mock import Mock

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QPushButton

from result_details import ResultDetailsDialog
from warehouse import WarehouseItem, WarehouseResult
from warehouse_ui import WarehouseBatchDialog


class WarehouseResultDetailsTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_double_click_opens_complete_untruncated_result(self):
        dialog = WarehouseBatchDialog([WarehouseItem('12345')], 'receive', Mock())
        try:
            long_detail = 'detalle ' * 3000
            dialog.results[0] = WarehouseResult(
                dialog.items[0], status='failed', step='Validar', detail=long_detail)
            dialog._open_result_details(0, 5)
            viewer = dialog._result_dialogs[-1].viewer.toPlainText()
            self.assertIn('OT original: 12345', viewer)
            self.assertIn('Paso: Validar', viewer)
            self.assertIn(long_detail, viewer)
        finally:
            dialog.close()
            for child in list(dialog._result_dialogs):
                child.close()
            dialog.deleteLater()
            self.app.processEvents()

    def test_copy_sat_child_copies_exact_identifier(self):
        dialog = ResultDetailsDialog('Resultado', 'Información', sat_ot='4494618')
        try:
            self.assertFalse(dialog.copy_ot_button.isHidden())
            self.assertNotIn('Abrir OT SAT',[button.text() for button in dialog.findChildren(QPushButton)])
            dialog.copy_ot_button.click()
            self.assertEqual(self.app.clipboard().text(), '4494618')
        finally:
            dialog.close()

    def test_sat_copy_button_is_hidden_without_child(self):
        dialog = ResultDetailsDialog('Resultado', 'Información')
        try:
            self.assertTrue(dialog.copy_ot_button.isHidden())
        finally:
            dialog.close()
