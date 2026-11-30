"""Warehouse recovery controls and explicit user intent; no Maximo connection."""
import tests
from pathlib import Path
from threading import Lock
import time
from unittest import TestCase
from unittest.mock import Mock, patch
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget
from tests.test_support import temporary_directory
from warehouse import WarehouseItem, WarehouseResult
from warehouse_recovery import RecoveryStore
from warehouse_ui import WarehouseBatchDialog, WarehouseThread


class WarehouseRetryUiTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=QApplication.instance() or QApplication([])

    def setUp(self):
        temp=temporary_directory();self.folder=Path(temp.__enter__())
        self.addCleanup(temp.__exit__,None,None,None)
        self.dialogs=[]
        self.addCleanup(self.cleanup_dialogs)

    def cleanup_dialogs(self):
        for dialog in self.dialogs:
            dialog.deleteLater()
        self.app.processEvents()

    def dialog(self,items=None,**kwargs):
        dialog=WarehouseBatchDialog(items or [WarehouseItem('1')],'receive_sat_internal',Mock(),
                                    report_folder=self.folder,**kwargs)
        self.dialogs.append(dialog)
        return dialog

    def test_failure_without_pending_record_can_retry_but_cancel_never_launches(self):
        dialog=self.dialog()
        dialog._completed([WarehouseResult(dialog.items[0],status='failed',step='Abrir ficha',detail='Timeout')])
        self.assertEqual(dialog.recheck_button.text(),'Revisar y reintentar')
        self.assertFalse(dialog.recheck_button.isHidden())
        self.assertTrue(dialog.start_button.isHidden())
        with patch.object(dialog,'_launch_worker') as launch, \
                patch('warehouse_ui.QMessageBox.question',return_value=QMessageBox.No):
            dialog.start_recovery()
        launch.assert_not_called()
        with patch.object(dialog,'_launch_worker') as launch, \
                patch('warehouse_ui.QMessageBox.question',return_value=QMessageBox.Yes):
            dialog.start_recovery()
        launch.assert_called_once_with([],resume_warehouse=True)

    def test_saved_pending_attempt_from_history_uses_same_recovery_button(self):
        dialog=self.dialog(recovery_only=True)
        store=RecoveryStore(self.folder)
        store.begin(dialog.items[0],'receive_sat_internal',{'Activo':'A','Nº de serie':'S','Planta':'P'},'WAPPR',0,
                    reviewed_request={'kind':'warehouse-v1','action':'receive_sat_internal','details':'Texto','sat_laboratory':'LAB-ARA'})
        self.assertEqual(dialog.start_button.text(),'Revisar y reintentar')
        self.assertTrue(dialog.recheck_button.isHidden())
        with patch.object(dialog,'_launch_worker') as launch, \
                patch('warehouse_ui.QMessageBox.question',return_value=QMessageBox.Yes):
            dialog.start_operation()
        self.assertEqual(launch.call_args.args[0][0]['item']['ot'],'1')
        self.assertTrue(launch.call_args.kwargs['resume_warehouse'])

    def test_resolved_batch_only_keeps_close_control(self):
        dialog=self.dialog()
        dialog._completed([WarehouseResult(dialog.items[0],status='success',local_status_saved=True,
                                           verified_status='ISSUE')])
        self.assertTrue(dialog.start_button.isHidden())
        self.assertTrue(dialog.recheck_button.isHidden())
        self.assertTrue(dialog.stop_button.isHidden())
        self.assertTrue(dialog.retry_button.isHidden())
        self.assertFalse(dialog.close_button.isHidden())

    def test_failure_prompt_contains_stage_and_cause_and_reuses_recovery_action(self):
        dialog=self.dialog()
        dialog.results=[WarehouseResult(dialog.items[0],status='uncertain',step='Completar detalles SAT',detail='Tiempo agotado')]
        dialog.show()
        prompt=Mock();retry=object();dismiss=object()
        prompt.addButton.side_effect=[retry,dismiss];prompt.clickedButton.return_value=retry
        with patch('warehouse_ui.QMessageBox',return_value=prompt), \
                patch.object(dialog,'start_recovery') as resume:
            dialog._on_worker_finished()
        message=prompt.setInformativeText.call_args.args[0]
        self.assertIn('Completar detalles SAT',message)
        self.assertIn('Tiempo agotado',message)
        resume.assert_called_once_with(confirmed=True)

    def test_user_stop_does_not_open_failure_prompt(self):
        dialog=self.dialog();dialog.show();dialog._stop_requested_by_user=True
        dialog.results=[WarehouseResult(dialog.items[0],status='uncertain')]
        with patch('warehouse_ui.QMessageBox') as prompt:
            dialog._on_worker_finished()
        prompt.assert_not_called()

    def test_worker_dispatches_explicit_resume_with_original_batch_results(self):
        items=[WarehouseItem('1'),WarehouseItem('2')]
        previous=[WarehouseResult(items[0],status='success',verified_status='ISSUE',local_status_saved=True),
                  WarehouseResult(items[1],status='failed')]
        worker=WarehouseThread(items,'receive_sat_internal',self.folder/'retry-events.jsonl',
            details={'2':'Motivo'},sat_laboratory='LAB-ARA',recoveries=[],previous_results=previous,resume_warehouse=True)
        completed=[];worker.completed.connect(completed.append)
        def recover(items,action,**kwargs):
            kwargs['progress'](1,WarehouseResult(items[1],status='uncertain',detail='No confirmado'))
            return tuple(previous)
        with patch('warehouse_transport.retry_warehouse',side_effect=recover) as retry, \
                patch('warehouse_transport.reverify_pending') as readonly, \
                patch('warehouse_transport.run_live') as fresh:
            worker.run()
        readonly.assert_not_called();fresh.assert_not_called()
        self.assertEqual(retry.call_args.kwargs['sat_laboratory'],'LAB-ARA')
        self.assertEqual(retry.call_args.kwargs['details'],{'2':'Motivo'})
        self.assertEqual(completed[0][0],previous[0])
        self.assertEqual(completed[0][1].status,'uncertain')

    def test_finished_worker_releases_update_lock_before_offering_retry(self):
        parent=QWidget();parent.update_lock=Lock()
        self.addCleanup(parent.deleteLater)
        dialog=self.dialog(parent=parent)
        checked=[]
        def offer():
            acquired=parent.update_lock.acquire(False)
            checked.append(acquired)
            if acquired:parent.update_lock.release()
        def run(items,action,**kwargs):
            result=WarehouseResult(items[0],status='failed',detail='Timeout')
            kwargs['progress'](0,result)
            return (result,)
        with patch.object(dialog,'_on_worker_finished',side_effect=offer), \
                patch('warehouse_transport.run_live',side_effect=run):
            dialog._launch_worker()
            limit=time.monotonic()+5
            while not checked and time.monotonic()<limit:QTest.qWait(10)
        self.assertEqual(checked,[True])
