"""Offline tests; never print, contact Maximo or load real credentials."""
import tests
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from contextlib import ExitStack
import report_stamp as stamp
import maximo_client as client
from config import AppConfig


class ReportStampTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.logs = self.root / 'almacen-operaciones'; self.logs.mkdir()
        self.db = self.root / 'data.db'
        self.connection = patch.object(stamp, 'get_connection', side_effect=lambda: sqlite3.connect(self.db))
        self.connection.start(); self.addCleanup(self.connection.stop)
        self.log_patch = patch.object(stamp, 'LOG_DIR', self.root)
        self.log_patch.start(); self.addCleanup(self.log_patch.stop)

    def test_only_verified_discard_is_remembered_and_survives_later_queries(self):
        for result in ({'ot':'4443840','status':'CLOSE'},
                       {'ot':'4443840','status':'CLOSE','action':'close'},
                       {'ot':'4443840','status':'INPRG','action':'discard'},
                       {'ot':'4443840','status':'CLOSE','action':'discard','cancelled':True}):
            self.assertFalse(stamp.record_verified_discard(result))
        self.assertEqual(stamp.verified_discard_ots(),set())
        result={'ot':'4443840','status':'CLOSE','action':'discard'}
        self.assertTrue(stamp.record_verified_discard(result))
        self.assertTrue(stamp.record_verified_discard(result))
        self.assertEqual(stamp.verified_discard_ots(),{'4443840'})

    def test_old_successful_reports_are_imported_but_timeouts_are_not(self):
        for index, (action,status,final,ot) in enumerate([
            ('technician_discard','success','CLOSE','4443840'),
            ('technician_close','success','CLOSE','4443841'),
            ('technician_discard','pending_verification','CLOSE','4443842'),
            ('technician_discard','success','INPRG','4443843')]):
            (self.logs/f'repair-{index}-result.json').write_text(json.dumps({
                'action':action,'results':[{'item':{'ot':ot},'status':status,'verified_status':final}]}))
        (self.logs/'repair-bad-result.json').write_text('{broken')
        self.assertEqual(stamp.verified_discard_ots(),{'4443840'})

    def test_color_requires_html_desktop_print_enabled_stamp_and_positive_evidence(self):
        for enabled, known, action, expected in [
            (True,True,'print',True), (False,True,'print',False),
            (True,False,'print',False), (True,True,None,False),
            (True,True,'pdf',False)]:
            with self.subTest(enabled=enabled,known=known,action=action):
                cfg=AppConfig(repair_irreparable_stamp_enabled=enabled,repair_extension_enabled=True)
                driver=Mock()
                driver.find_element.return_value.is_displayed.return_value=True
                driver.find_element.return_value.is_enabled.return_value=True
                driver.find_element.return_value.get_attribute.return_value='4443840'
                with patch.object(client,'load_config',return_value=cfg), \
                     patch.object(stamp,'verified_discard_ots',return_value={'4443840'} if known else set()), \
                     patch.object(client,'create_edge_profile',return_value='fake-profile'), \
                     patch.object(client,'setup_driver',return_value=driver) as setup, \
                     patch.object(client,'login'),patch.object(client,'open_workorders_app'), \
                     patch.object(client,'start_repair_report'),patch.object(client,'_start_ot_action_watcher'), \
                     patch.object(client,'wait_for',side_effect=lambda d,condition,*a,**k:condition(d)):
                    client.open_ot('4443840',report_action=action)
                self.assertEqual(setup.call_args.kwargs.get('report_color',False),expected)
                seed=next(c for c in driver.execute_script.call_args_list if 'discardedOts' in c.args[0])
                self.assertEqual(seed.args[1],['4443840'] if enabled and known else [])

    def test_print_preferences_default_to_bw_and_only_explicit_color_changes_it(self):
        self.assertFalse(json.loads(client.visible_ot_print_preferences()['appState'])['isColorEnabled'])
        color=json.loads(client.visible_ot_print_preferences(color=True)['appState'])
        self.assertTrue(color['isColorEnabled']); self.assertFalse(color['isHeaderFooterEnabled'])

    def test_setting_defaults_true_and_rejects_invalid_values(self):
        self.assertTrue(AppConfig().repair_irreparable_stamp_enabled)
        self.assertFalse(AppConfig(repair_irreparable_stamp_enabled=False).repair_irreparable_stamp_enabled)
        self.assertTrue(AppConfig(repair_irreparable_stamp_enabled='false').repair_irreparable_stamp_enabled)

    def test_setting_load_save_and_discard(self):
        from tests.test_ui_workorder_start import settings_window
        from PySide6.QtWidgets import QApplication
        app=QApplication.instance() or QApplication([])
        w=settings_window()
        try:
            self.assertTrue(w.repair_stamp_check.isChecked())
            self.assertTrue(w.printing_card.isAncestorOf(w.repair_stamp_check))
            w.repair_stamp_check.setChecked(False)
            self.assertTrue(w.settings_dirty())
            with patch('ui_qt.save_config') as save:
                w.save_settings(show_feedback=False)
            self.assertFalse(save.call_args.args[0].repair_irreparable_stamp_enabled)
            w.repair_stamp_check.setChecked(True)
            w._load_config()
            self.assertFalse(w.repair_stamp_check.isChecked())
        finally:
            w.deleteLater();app.processEvents()

    def test_origin_company_preferences_default_to_atm_and_line_9_and_persist(self):
        from tests.test_ui_workorder_start import settings_window
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        ui = settings_window()
        try:
            self.assertEqual(ui.repair_origin_mode_combo.currentData(), "selected")
            self.assertEqual(ui.repair_origin_projects.selected_values(), ["ATM", "Línea 9"])
            ui.filter_choices_cache = {"clients": ["ATM", "TMB"]}
            ui._set_repair_origin_projects(["ATM", "TMB"])
            self.assertTrue(ui.settings_dirty())
            ui.repair_origin_mode_combo.setCurrentIndex(ui.repair_origin_mode_combo.findData("all"))
            self.assertFalse(ui.repair_origin_projects.isEnabled())
            with patch('ui_qt.save_config') as save:
                self.assertTrue(ui.save_settings(show_feedback=False))
            cfg = save.call_args.args[0]
            self.assertEqual(cfg.repair_origin_mode, "all")
            self.assertEqual(cfg.repair_origin_projects, ["ATM", "TMB"])
            self.assertFalse(ui.settings_dirty())
        finally:
            ui.deleteLater()
            app.processEvents()

    def test_extension_discard_updates_stamp_without_changing_session_color(self):
        driver=Mock();driver._maximo_report_stamp_enabled=True
        client._remember_discard_for_reports(driver,{'ot':'4443840','status':'CLOSE','action':'discard'})
        self.assertEqual(stamp.verified_discard_ots(),{'4443840'})
        self.assertIn('discardedOts',driver.execute_script.call_args.args[0])
        self.assertEqual(driver.execute_script.call_args.args[1],'4443840')
        driver.execute_cdp_cmd.assert_not_called()
        driver.execute_script.side_effect=RuntimeError('storage unavailable')
        with self.assertLogs(level='WARNING'):
            client._remember_discard_for_reports(driver,{'ot':'4443840','status':'CLOSE','action':'discard'})
        driver._maximo_report_stamp_enabled=False;driver.execute_script.reset_mock()
        client._remember_discard_for_reports(driver,{'ot':'4443840','status':'CLOSE','action':'discard'})
        driver.execute_script.assert_not_called()

    def mock_report(self, *, enabled=True, result=None, detected=False, action='print'):
        cfg = AppConfig(repair_irreparable_stamp_enabled=enabled)
        drivers = [Mock(), Mock()]
        for driver in drivers:
            driver.find_element.return_value.is_displayed.return_value = True
            driver.find_element.return_value.is_enabled.return_value = True
            driver.find_element.return_value.get_attribute.return_value = '4458983'
        with ExitStack() as context:
            context.enter_context(patch.object(client, 'load_config', return_value=cfg))
            context.enter_context(patch.object(stamp, 'verified_discard_ots', return_value=set()))
            detect = context.enter_context(patch.object(stamp, 'verify_loaded_discard', return_value=detected))
            context.enter_context(patch.object(client, 'create_edge_profile', side_effect=['profile-1', 'profile-2']))
            setup = context.enter_context(patch.object(client, 'setup_driver', side_effect=drivers))
            for name in ('login', 'open_workorders_app', '_start_ot_action_watcher', 'cleanup_edge_profile'):
                context.enter_context(patch.object(client, name))
            start = context.enter_context(patch.object(client, 'start_repair_report'))
            context.enter_context(patch.object(client, 'wait_for', side_effect=lambda d, condition, *a, **k: condition(d)))
            client.open_ot('4458983', report_action=action, verified_repair=result)
        return setup, detect, start, drivers

    def test_auto_print_uses_verified_result_even_without_local_evidence(self):
        setup, detect, start, drivers = self.mock_report(result={
            'ot': '4458983', 'action': 'discard', 'status': 'CLOSE'})
        self.assertTrue(setup.call_args.kwargs['report_color'])
        self.assertEqual(setup.call_count, 1)
        detect.assert_not_called()
        start.assert_called_once()
        seed = next(c for c in drivers[0].execute_script.call_args_list if 'discardedOts' in c.args[0])
        self.assertEqual(seed.args[1], ['4458983'])

    def test_reprint_of_discard_from_another_pc_checks_history_then_prints_once_in_color(self):
        setup, detect, start, drivers = self.mock_report(detected=True)
        self.assertEqual(setup.call_count, 2)
        self.assertFalse(setup.call_args_list[0].kwargs.get('report_color', False))
        self.assertTrue(setup.call_args_list[1].kwargs['report_color'])
        detect.assert_called_once_with(drivers[0], '4458983')
        drivers[0].quit.assert_called_once()
        start.assert_called_once_with(drivers[1], '4458983', 'print', close_after_direct_print=False)
        seed = next(c for c in drivers[1].execute_script.call_args_list if 'discardedOts' in c.args[0])
        self.assertEqual(seed.args[1], ['4458983'])

    def test_wrong_ot_cannot_reuse_another_discard_result(self):
        setup, detect, start, _ = self.mock_report(result={
            'ot': '4458984', 'action': 'discard', 'status': 'CLOSE'})
        self.assertFalse(setup.call_args.kwargs.get('report_color', False))
        detect.assert_called_once()

    def test_disabled_stamp_and_native_pdf_never_trigger_history_or_color_restart(self):
        for enabled, action in ((False, 'print'), (True, 'pdf')):
            with self.subTest(enabled=enabled, action=action):
                setup, detect, start, _ = self.mock_report(enabled=enabled, action=action,
                    result={'ot': '4458983', 'action': 'discard', 'status': 'CLOSE'})
                self.assertEqual(setup.call_count, 1)
                self.assertFalse(setup.call_args.kwargs.get('report_color', False))
                detect.assert_not_called()

    def test_live_check_requires_closed_ot_and_positive_complete_history(self):
        driver = Mock()
        for state, count, expected in (('ISSUE', 1, False), ('CLOSE', 0, False), ('CLOSE', 1, True)):
            with self.subTest(state=state, count=count), \
                    patch.object(client, 'read_workorder_status', return_value=state) as read, \
                    patch('workorder_start.WorkorderStarter'), \
                    patch('warehouse_transport.read_workflow_history_count', return_value=count) as history:
                self.assertEqual(stamp.verify_loaded_discard(driver, '4458983'), expected)
                read.assert_called_once_with(driver, '4458983', already_loaded=True)
                self.assertEqual(history.called, state == 'CLOSE')
        self.assertIn('4458983', stamp.verified_discard_ots())

    def test_incomplete_history_stops_instead_of_silently_printing_without_stamp(self):
        with patch.object(client, 'read_workorder_status', return_value='CLOSE'), \
                patch('workorder_start.WorkorderStarter'), \
                patch('warehouse_transport.read_workflow_history_count', side_effect=RuntimeError('Timeout')):
            with self.assertRaisesRegex(RuntimeError, 'no se pudo comprobar el desecho'):
                stamp.verify_loaded_discard(Mock(), '4458983')
        self.assertEqual(stamp.verified_discard_ots(), set())

    def test_desktop_passes_verified_result_to_the_report_task(self):
        from ui_qt import MaximoDesktopWindow
        host = SimpleNamespace(_closing=False, _credentials_ready=lambda: True,
            cfg=AppConfig(), status=Mock(), ot_sessions=[], workorder_started=Mock(),
            workorder_closed=Mock(), _start_task=Mock())
        result = {'ot': '4458983', 'action': 'discard', 'status': 'CLOSE'}
        MaximoDesktopWindow.open_repair_report(host, '4458983', 'print', verified_repair=result)
        with patch('ui_qt.open_ot') as open_report:
            host._start_task.call_args.args[0]()
        self.assertEqual(open_report.call_args.kwargs['verified_repair'], result)
