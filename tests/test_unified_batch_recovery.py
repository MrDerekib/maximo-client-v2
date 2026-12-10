"""One recovery action across roles, retaining conservative SAT submission guards."""
import tests
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication
from failure_catalog import default_selection
from technician_sat import TechnicianSatPlan, saved_request
from technician_sat_ui import TechnicianSatDialog
from tests.test_support import temporary_directory
from warehouse import WarehouseItem, WarehouseResult
from warehouse_recovery import RecoveryStore
from warehouse_ui import WarehouseBatchDialog


class UnifiedBatchRecoveryTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = temporary_directory()
        self.folder = Path(temp.__enter__())
        self.addCleanup(temp.__exit__, None, None, None)
        self.store = RecoveryStore(self.folder)
        self.dialogs = []
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for dialog in self.dialogs:
            dialog.deleteLater()
        self.app.processEvents()

    def dialog(self, items=None, action='technician_sat_external', **kwargs):
        dialog = WarehouseBatchDialog(items or [WarehouseItem('1')], action, Mock(),
                                      report_folder=self.folder, **kwargs)
        self.dialogs.append(dialog)
        return dialog

    def plan(self, item, reason='Motivo original'):
        return TechnicianSatPlan(item, '0,5', 'stock', reason, default_selection())

    def record(self, item):
        return self.store.begin(item, 'technician_sat_external',
            {'Activo': 'A', 'Nº de serie': 'S', 'Planta': 'LAB-BAD'}, 'APPR',
            preparing=True, reviewed_request=saved_request(self.plan(item)))

    def test_both_roles_only_offer_useful_controls_before_and_after_success(self):
        for action in ('technician_sat_external', 'receive',
                       'receive_sat_internal', 'receive_sat_external', 'dispatch'):
            with self.subTest(action=action):
                dialog = self.dialog(action=action)
                for button in (dialog.stop_button, dialog.recheck_button):
                    self.assertTrue(button.isHidden())
                self.assertFalse(dialog.start_button.isHidden())
                self.assertFalse(dialog.close_button.isHidden())
                dialog._completed([WarehouseResult(dialog.items[0], status='success', local_status_saved=True)])
                for button in (dialog.start_button, dialog.stop_button, dialog.recheck_button):
                    self.assertTrue(button.isHidden())
                self.assertFalse(dialog.close_button.isHidden())

    def test_technician_recovery_checks_pending_attempt_before_reopening_form(self):
        dialog = self.dialog(recovery_only=True)
        record = self.record(dialog.items[0])
        with patch.object(dialog, '_launch_worker') as launch, \
                patch.object(dialog, 'start_preparation_retry') as form:
            dialog.start_recovery()
        launch.assert_called_once_with([record])
        form.assert_not_called()
        dialog.results = [WarehouseResult(dialog.items[0], status='failed', operation_id=record['operation_id'])]
        dialog.show()
        with patch.object(dialog, 'start_preparation_retry') as form:
            dialog._on_worker_finished()
        form.assert_called_once()
        self.assertFalse(dialog._technician_recovery_active)

    def test_uncertain_route_can_only_be_rechecked_and_never_opens_retry_form(self):
        dialog = self.dialog(recovery_only=True)
        record = self.record(dialog.items[0])
        self.store.update(record, 'route_attempted', route_attempted=True)
        with patch.object(dialog, '_launch_worker'):
            dialog.start_recovery()
        dialog.results = [WarehouseResult(dialog.items[0], status='uncertain', operation_id=record['operation_id'])]
        dialog.show()
        with patch.object(dialog, 'start_preparation_retry') as form:
            dialog._on_worker_finished()
        form.assert_not_called()

    def test_mixed_batch_restores_saved_and_unstarted_inputs_without_completed_or_uncertain_rows(self):
        items = [WarehouseItem(str(i)) for i in range(1, 6)]
        dialog = self.dialog(items)
        dialog.technician_plans = tuple(self.plan(item, 'Motivo '+item.ot) for item in items)
        record = self.record(items[0])
        dialog.results = [
            WarehouseResult(items[0], status='failed', operation_id=record['operation_id']),
            WarehouseResult(items[1], status='stopped'),
            WarehouseResult(items[2], status='success', local_status_saved=True),
            WarehouseResult(items[3], status='uncertain'),
            WarehouseResult(items[4], status='failed', operation_id='lost-evidence'),
        ]
        with patch('technician_sat_ui.TechnicianSatDialog', wraps=TechnicianSatDialog) as factory:
            dialog.start_preparation_retry()
        child = dialog._retry_dialogs[0]
        self.dialogs.append(child)
        # Close before the queued, read-only Maximo preview starts.
        child._preview_closed = True
        self.assertEqual([i.ot for i in factory.call_args.args[0]], ['1', '2'])
        self.assertEqual(child.technician_retries, {'1': record['operation_id']})
        self.assertEqual(child.inputs['1']['reason'].text(), 'Motivo original')
        self.assertEqual(child.inputs['2']['reason'].text(), 'Motivo 2')
        self.assertEqual(child.inputs['2']['duration'].text(), '0,5')
        self.assertEqual(child.inputs['2']['incident'].text(), 'stock')
        self.assertIsNone(child._worker)
        self.assertIsNone(child._preview_worker)

    def test_completion_found_during_check_does_not_repeat_preparation(self):
        dialog = self.dialog(recovery_only=True)
        self.record(dialog.items[0])
        with patch.object(dialog, '_launch_worker'):
            dialog.start_recovery()
        dialog.results = [WarehouseResult(dialog.items[0], status='success', local_status_saved=True)]
        dialog.show()
        with patch.object(dialog, 'start_preparation_retry') as form, patch('warehouse_ui.QMessageBox') as prompt:
            dialog._on_worker_finished()
        form.assert_not_called()
        prompt.assert_not_called()

    def test_failure_prompt_is_also_used_for_technician_and_calls_the_single_action(self):
        dialog = self.dialog()
        dialog.results = [WarehouseResult(dialog.items[0], status='failed',
                                         step='Preparar horas', detail='Tiempo agotado')]
        dialog.show()
        prompt = Mock()
        retry, dismiss = object(), object()
        prompt.addButton.side_effect = [retry, dismiss]
        prompt.clickedButton.return_value = retry
        with patch('warehouse_ui.QMessageBox', return_value=prompt), patch.object(dialog, 'start_recovery') as recover:
            dialog._on_worker_finished()
        message = prompt.setInformativeText.call_args.args[0]
        self.assertIn('Preparar horas', message)
        self.assertIn('Tiempo agotado', message)
        recover.assert_called_once_with(confirmed=True)

    def test_failed_initial_preview_can_be_retried_without_submitting(self):
        dialog = TechnicianSatDialog([WarehouseItem('1')], Mock(), autoload=False,
                                     report_folder=self.folder, selection=default_selection())
        self.dialogs.append(dialog)
        dialog._preview_failed('Tiempo agotado')
        self.assertFalse(dialog.recheck_button.isHidden())
        self.assertTrue(dialog.start_button.isHidden())
        self.assertEqual(dialog.recheck_button.text(), 'Revisar y reintentar')
        with patch.object(dialog, 'start_preview') as preview, patch.object(dialog, '_launch_worker') as launch:
            dialog.recheck_button.click()
        preview.assert_called_once()
        launch.assert_not_called()
