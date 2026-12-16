"""Manual cache refresh and one-time automatic reads, without Maximo access."""
import tests
import sqlite3
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import Mock, patch
from tests import test_filters as fixtures
import db
import updater


class InformationRefreshTests(TestCase):
    def setUp(self):
        self.f=fixtures.FilterTests('runTest');self.f.setUp();self.addCleanup(self.f.doCleanups)
        with closing(sqlite3.connect(self.f.path)) as conn:
            conn.execute('UPDATE maximo SET Activo=1');conn.commit()

    def test_migration_of_legacy_modes_and_single_batch(self):
        import config
        for status in (False, True):
            for fault, detail in ((False, False), (False, True), (True, False), (True, True)):
                with self.subTest(status=status, fault=fault, detail=detail):
                    cfg = config.AppConfig(reconciliation_enabled=status, reconciliation_batch_size=7,
                                           fault_descriptions_enabled=fault, detailed_descriptions_enabled=detail,
                                           fault_description_batch_size=3)
                    self.assertEqual(cfg.information_preset, 'full')
                    self.assertEqual(cfg.information_batch_size, 3 if not status and (fault or detail) else 7)
                    saved = config._config_data(cfg)
                    self.assertTrue(saved['reconciliation_enabled'])
                    self.assertTrue(saved['fault_descriptions_enabled'])
                    self.assertTrue(saved['detailed_descriptions_enabled'])
                    self.assertEqual(config.AppConfig(**saved).information_preset, 'full')
        self.assertEqual(config.AppConfig().information_preset, 'full')
        for value, expected in ((-1, 1), ('12', 12), (200, 100), ('x', 5), (False, 5)):
            cfg = config.AppConfig(information_preset='off', information_batch_size=value,
                                   fault_descriptions_enabled=True, reconciliation_enabled=True)
            self.assertEqual(cfg.information_batch_size, expected)
            self.assertFalse(cfg.full_information)
            self.assertFalse(cfg.reconciliation_enabled)
        self.assertEqual(config.AppConfig(information_preset='unknown').information_preset, 'off')

    def test_legacy_config_file_round_trip_and_preset_precedence(self):
        import config
        import json
        from pathlib import Path
        path = Path(self.f.path).with_suffix('.json')
        with patch.object(config, 'CONFIG_PATH', path), patch.object(config, 'ensure_user_directories'), \
             patch.object(config, '_migrate_legacy_storage'), patch.object(config, '_sanitize_legacy_artifacts'), \
             patch.object(config, 'load_credentials', return_value=('', '')), patch.object(config, 'save_credentials'):
            with patch.object(config, 'initialize_history'):
                self.assertEqual(config.load_config().information_preset, 'full')
            self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['information_preset'], 'full')
            for data, expected in (({}, 'full'), ({'reconciliation_enabled': False}, 'full'),
                                   ({'reconciliation_enabled': True}, 'full'),
                                   ({'information_preset': 'off'}, 'off'),
                                   ({'information_preset': 'status'}, 'status'),
                                   ({'information_preset': 'full'}, 'full')):
                with self.subTest(data=data):
                    path.write_text(json.dumps(data), encoding='utf-8')
                    cfg = config.load_config()
                    self.assertEqual(cfg.information_preset, expected)
                    config.save_config(cfg)
                    self.assertEqual(config.load_config().information_preset, expected)
            path.write_text(json.dumps(dict(reconciliation_enabled=False, fault_descriptions_enabled=True,
                                            fault_description_batch_size=9)), encoding='utf-8')
            cfg = config.load_config()
            self.assertEqual((cfg.information_preset, cfg.information_batch_size), ('full', 9))
            cfg.set_information('status', 8)
            config.save_config(cfg)
            saved = json.loads(path.read_text(encoding='utf-8'))
            self.assertFalse(saved['fault_descriptions_enabled'])
            saved.update(fault_descriptions_enabled=True, reconciliation_batch_size=25)
            path.write_text(json.dumps(saved), encoding='utf-8')
            restored = config.load_config()
            self.assertEqual((restored.information_preset, restored.information_batch_size), ('status', 8))
            self.assertFalse(restored.fault_descriptions_enabled)

    def test_active_orders_precede_570_untouched_historical_orders(self):
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Activo=0,Seguimiento='CLOSE'")
            conn.executemany("INSERT INTO maximo (OT,Seguimiento) VALUES (?,'APPR')",
                             [(str(n),) for n in range(1000, 1570)])
            conn.execute("INSERT INTO maximo (OT,Activo,Seguimiento) VALUES ('9999',1,'APPR')")
        self.assertEqual([r.ot for r in db.information_candidates('full', limit=5)],
                         ['9999', '1569', '1568', '1567', '1566'])   # most recent historical OT first
        self.assertEqual(db.information_candidates('status', limit=1)[0].ot, '1569')
        db.mark_fault_description_attempt('9999')
        db.mark_detailed_description_attempt('9999')
        self.assertEqual(db.information_candidates('full', limit=1)[0].ot, '1569')

    def test_combined_batch_one_visit_per_ot_and_history_retry_guard(self):
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Activo=NULL,Seguimiento='APPR' WHERE OT IN ('1','3')")
        db.mark_reconciliation_attempt('3')
        db.mark_detailed_description_attempt('2')
        db.apply_fault_description('4', '')
        self.assertEqual(db.information_counts('off'), (0, 0))
        self.assertEqual(db.information_counts('status'), (1, 0))
        self.assertEqual(db.information_counts('full'), (1, 2))
        self.assertEqual([r.fields for r in db.information_candidates('full')],
                         [('detail',), ('fault',), ('status', 'fault', 'detail')])
        with patch.object(updater, '_new_background_browser', return_value=(Mock(), None)) as launch, \
             patch.object(updater, 'open_information_record') as opened, \
             patch.object(updater, 'read_workorder_status', return_value='CLOSE') as status, \
             patch.object(updater, 'read_workorder_fault_description', return_value='Fallo') as fault, \
             patch.object(updater, 'read_workorder_detailed_description', return_value=('Texto','Texto')) as detail, \
             patch.object(updater, 'open_workorders_app'):
            self.assertEqual(updater.read_workorder_information('off'), 0)
            launch.assert_not_called()
            self.assertEqual(updater.read_workorder_information('full', limit=3), 5)
            self.assertEqual([call.args[1] for call in opened.call_args_list], ['4','2','1'])
            launch.assert_called_once()
            status.assert_called_once()
            self.assertEqual(fault.call_count, 2)
            self.assertEqual(detail.call_count, 2)
        self.assertEqual(db.information_counts('full'), (0, 0))
        self.assertEqual(db.get_fault_description('1'), 'Fallo')
        self.assertTrue(db.is_inactive_record('1'))

    def test_status_change_time_is_optional_and_not_the_check_time(self):
        import maximo_client as client
        from shared_history import stamp
        driver, widget = Mock(), Mock()
        driver.find_elements.return_value = [widget]
        for attribute, value in (('title', '7/02/25 11:12:13'), ('prekeyvalue', '07/02/2025 11:12:13'),
                                 ('value', '07/02/25 11:12:13')):
            widget.get_attribute.side_effect = lambda name: value if name == attribute else ''
            self.assertEqual(client.read_status_change_time(driver), stamp('2025-02-07T11:12:13'))
        widget.get_attribute.side_effect = lambda name: '1700000000000' if name == 'dojovalue' else '07/02/25 11:12:13'
        self.assertEqual(client.read_status_change_time(driver), datetime.fromtimestamp(1700000000, timezone.utc).isoformat())
        widget.get_attribute.side_effect = lambda name: '12345' if name == 'dojovalue' else '07/02/25 11:12:13'
        self.assertEqual(client.read_status_change_time(driver), stamp('2025-02-07T11:12:13'))
        widget.get_attribute.side_effect = RuntimeError('widget unavailable')
        self.assertIsNone(client.read_status_change_time(driver))
        widget.get_attribute.side_effect = lambda name: 'bad-date'
        self.assertIsNone(client.read_status_change_time(driver))
        driver.find_elements.return_value = []
        self.assertIsNone(client.read_status_change_time(driver))
        self.worker(['Fallo'], [('Texto','Texto')])
        with patch.object(updater, 'read_status_change_time', return_value=stamp('2025-02-07T11:12:13')):
            self.assertEqual(updater.read_workorder_information('off', force_ots=['1']), 3)
        with closing(db.get_connection()) as conn:
            row = conn.execute("SELECT Fecha_cambio_estado, Ultima_comprobacion_estado FROM maximo WHERE OT='1'").fetchone()
            self.assertEqual(row[0], '2025-02-07T11:12:13')
            self.assertGreater(row[1], row[0])
        db.apply_observed_status('1','CLOSE')
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute("SELECT Fecha_cambio_estado FROM maximo WHERE OT='1'").fetchone()[0], row[0])
        db.apply_warehouse_status('1','ISSUE')
        with closing(db.get_connection()) as conn:
            self.assertIsNone(conn.execute("SELECT Fecha_cambio_estado FROM maximo WHERE OT='1'").fetchone()[0])

    def test_open_form_only_uses_quicksearch_once_for_all_three_fields(self):
        import maximo_client as client
        driver, search, number, status, fault = (Mock() for _ in range(5))
        for element in (search, number, status, fault):
            element.is_displayed.return_value = True
            element.is_enabled.return_value = True
        number.get_attribute.return_value = '1'
        status.get_attribute.return_value = 'CLOSE'
        fault.get_attribute.return_value = 'Descripción'
        driver.find_elements.return_value = []
        driver.find_element.side_effect = lambda by, ident: {
            'quicksearch': search, 'mx45-tb': number, 'mx73-tb': status, 'mx46-tb': fault}[ident]
        with patch.object(client, 'wait_for', side_effect=lambda d, condition, *args, **kw: condition(d)), \
             patch.object(updater, '_new_background_browser', return_value=(driver, None)):
            self.assertEqual(updater.read_workorder_information(force_ots=['1']), 3)
        search.clear.assert_called_once()
        self.assertEqual(search.send_keys.call_count, 2)
        self.assertEqual(db.get_fault_description('1'), 'Descripción')

    def test_settings_show_and_save_full_after_migrating_disabled_reads(self):
        import config
        cfg = config.AppConfig(reconciliation_enabled=False, fault_descriptions_enabled=False,
                               detailed_descriptions_enabled=False, fault_description_batch_size=9)
        with self.f.qt_window(cfg) as (w, qt):
            self.assertEqual(w.information_combo.currentText(), 'Completa')
            self.assertEqual(w.information_batch_spin.value(), 9)
            self.assertTrue(w.save_settings(show_feedback=False))
            saved = config._config_data(qt.save_config.call_args.args[0])
            self.assertEqual((saved['information_preset'], saved['information_batch_size']), ('full', 9))

    def test_single_settings_preset_and_cancel_background_and_selection(self):
        with self.f.qt_window() as (w,qt):
            self.assertEqual(w.information_card.title(), "Información de OT")
            self.assertEqual(w.information_combo.currentData(), 'full')
            self.assertFalse(hasattr(w, 'reconcile_check'))
            self.assertFalse(hasattr(w, 'fault_descriptions_check'))
            w.information_combo.setCurrentIndex(w.information_combo.findData('off'))
            self.assertFalse(w.information_batch_spin.isEnabled())
            self.assertTrue(w.settings_dirty())
            self.assertTrue(w.save_settings(show_feedback=False))
            with patch.object(w, '_start_task') as start:
                w.start_background_information()
                start.assert_not_called()
            w.information_combo.setCurrentIndex(w.information_combo.findData('full'))
            w.information_batch_spin.setValue(8)
            self.assertTrue(w.save_settings(show_feedback=False))
            self.assertTrue(w.cfg.full_information)
            self.assertEqual(w.cfg.information_batch_size, 8)
            with patch.object(w, '_start_task') as start, patch.object(w, '_credentials_ready', return_value=True):
                w.start_background_information()
                w.start_background_information()
                self.assertEqual(start.call_count, 1)
                w.refresh_selected_information(['1'])
                self.assertEqual(start.call_count, 2)
                self.assertEqual(len(w._information_events), 2)
                w.cancel_information()
                self.assertTrue(all(event.is_set() for event in w._information_events))
                for call in reversed(start.call_args_list):
                    call.args[1](0)
            self.assertFalse(w.information_lock.locked())
            self.assertFalse(w.update_lock.locked())
            self.assertFalse(w.information_cancel_action.isEnabled())

    def test_successful_empty_reads_are_not_polled_again(self):
        self.assertTrue(db.apply_fault_description('1',''))
        self.assertTrue(db.apply_detailed_description('1','',''))
        self.assertNotIn('1',db.fault_description_candidates(minimum_age_hours=None))
        self.assertNotIn('1',db.detailed_description_candidates(minimum_age_hours=None))

    def test_all_recent_failures_wait_24_hours_but_manual_pending_scan_can_ignore_wait(self):
        for ot in ('1','2','3','4'):
            db.mark_fault_description_attempt(ot);db.mark_detailed_description_attempt(ot)
        self.assertEqual(db.fault_description_candidates(),[])
        self.assertEqual(db.detailed_description_candidates(),[])
        self.assertEqual(set(db.detailed_description_candidates(minimum_age_hours=None)),{'1','2','3','4'})

    def test_forced_refresh_overwrites_only_requested_fields_even_when_inactive(self):
        db.apply_fault_description('1','Old fault');db.apply_detailed_description('1','Old detail','Old detail')
        with closing(sqlite3.connect(self.f.path)) as conn:
            conn.execute("UPDATE maximo SET Activo=0,Seguimiento='CLOSE' WHERE OT='1'");conn.commit()
        self.assertFalse(db.apply_fault_description('1','No automatic overwrite'))
        self.assertTrue(db.apply_fault_description('1','Updated',force=True))
        self.assertTrue(db.apply_detailed_description('1','','',force=True))
        with closing(sqlite3.connect(self.f.path)) as conn:
            row=conn.execute("SELECT Descripcion_averia,Descripcion_detallada_texto,Activo,Seguimiento FROM maximo WHERE OT='1'").fetchone()
        self.assertEqual(row,('Updated','',0,'CLOSE'))

    def worker(self,fault,detail,status=None):
        stack=ExitStack();self.addCleanup(stack.close)
        for name,value in [('create_edge_profile','fake-profile'),('setup_driver',Mock()),('login',None),('open_workorders_app',None),('cleanup_edge_profile',None)]:
            stack.enter_context(patch.object(updater,name,return_value=value))
        stack.enter_context(patch.object(updater,'read_workorder_status',side_effect=status,return_value='CLOSE'))
        stack.enter_context(patch.object(updater,'open_information_record'))
        stack.enter_context(patch.object(updater,'read_workorder_fault_description',side_effect=fault))
        stack.enter_context(patch.object(updater,'read_workorder_detailed_description',side_effect=detail))
        return stack

    def test_direct_write_failure_is_isolated_to_one_order(self):
        self.worker(['Primera', 'Segunda'], [('Detalle', 'Detalle')])
        save = db.apply_fault_description

        first = [item.ot for item in db.information_candidates('full', limit=2)]
        failing, working = first       # the batch is the two most recent OT

        def persist(ot, *args, **kwargs):
            if ot == failing:
                raise sqlite3.OperationalError('locked')
            return save(ot, *args, **kwargs)

        with patch.object(updater, 'apply_fault_description', side_effect=persist), self.assertLogs(level='WARNING') as log:
            self.assertEqual(updater.read_workorder_information('full', limit=2), 2)
        self.assertIn(f'OT {failing}', log.output[0])
        self.assertEqual(db.get_fault_description(working), 'Segunda')
        self.assertEqual(db.get_fault_description(failing), '')
        self.assertEqual({ot for ot in ('1', '2', '3', '4') if db.get_fault_description(ot)} - {working}, set())

    def test_connection_errors_still_interrupt_batch(self):
        from login_guard import ConnectionHealth, MaximoNetworkError
        for error, expected in ((updater.MaximoConnectionError('login'), updater.MaximoConnectionError),
                                (updater.WebDriverException('net::ERR_CONNECTION_RESET'), MaximoNetworkError)):
            with self.subTest(error=error), patch('login_guard.connection_health', ConnectionHealth()), \
                 patch.object(updater, '_new_background_browser', return_value=(Mock(), None)), \
                 patch.object(updater, 'open_information_record', side_effect=error) as opened:
                with self.assertRaises(expected):
                    updater.read_workorder_information('full', limit=2)
                opened.assert_called_once()

    def test_manual_worker_refreshes_both_fields_and_only_explicit_selection(self):
        self.worker(['New fault'],[('New detail','<p>New detail</p>')])
        progress=Mock()
        with patch.object(updater,'information_candidates') as candidates:
            self.assertEqual(updater.read_workorder_information(limit=None,force_ots=['1','1'],preset='off',progress_callback=progress),3)
        candidates.assert_not_called()
        self.assertEqual(db.get_detailed_description('1')[0],'New detail')
        progress.assert_called_once_with(1,1,'1')
        with closing(sqlite3.connect(self.f.path)) as conn:
            self.assertIsNone(conn.execute("SELECT Ultima_lectura_averia FROM maximo WHERE OT='2'").fetchone()[0])

    def test_failed_forced_reads_preserve_old_cache_and_success_timestamps(self):
        stamp='2026-01-01T08:00:00'
        db.apply_fault_description('1','Old fault',stamp);db.apply_detailed_description('1','Old detail','Old detail',stamp)
        self.worker([RuntimeError('Cannot read fault')],[RuntimeError('Cannot read detail')])
        with self.assertLogs(level='WARNING'):
            self.assertEqual(updater.read_workorder_information(limit=None,force_ots=['1']),1)
        with closing(sqlite3.connect(self.f.path)) as conn:
            row=conn.execute("SELECT Descripcion_averia,Descripcion_detallada_texto,Ultima_lectura_averia,Ultima_lectura_detallada FROM maximo WHERE OT='1'").fetchone()
        self.assertEqual(row,('Old fault','Old detail',stamp,stamp))

    def test_ui_sends_only_selection_as_manual_job_and_releases_counters(self):
        with self.f.qt_window() as (w,qt):
            with patch.object(w,'_credentials_ready',return_value=True),patch.object(w,'_start_task') as start:
                w.refresh_selected_information(('1','2','1'))
                function,done,failed=start.call_args.args
                with patch.object(qt,'read_workorder_information',return_value=4) as read:
                    function(Mock())
                self.assertEqual(read.call_args.kwargs['force_ots'],('1','2'))
                self.assertEqual(read.call_args.kwargs['job_priority'],qt.MANUAL)
                self.assertTrue(start.call_args.kwargs['coordinated'])
                done(4)
                self.assertFalse(w.update_lock.locked());self.assertFalse(w.information_lock.locked())
                self.assertFalse(w._manual_information_pending)

    def test_manual_refresh_reports_the_outcome_of_each_ot_in_the_status_bar(self):
        from datetime import timedelta
        from shared_history import stamp
        with closing(sqlite3.connect(self.f.path)) as conn:
            conn.execute("UPDATE maximo SET Activo=NULL, Seguimiento='SAT EXT' WHERE OT IN ('1','2')");conn.commit()
        changed=datetime.now()-timedelta(hours=2)
        with self.f.qt_window() as (w,qt):
            with patch.object(w,'_credentials_ready',return_value=True),patch.object(w,'_start_task') as start:
                w.refresh_selected_information(('1','2'))
                done=start.call_args.args[1]
                db.apply_observed_status('1','CLOSE',changed_at=stamp(changed))
                db.apply_observed_status('2','SAT EXT')
                done(6)
            message=w.status.currentMessage()
            self.assertIn('OT 1: CLOSE desde '+changed.strftime('%d/%m %H:%M')+' → No activa',message)
            self.assertIn('OT 2: SAT EXT → Activa en Maximo (fuera de tu listado)',message)
            self.assertIn('6/6 campos',message)

    def test_row_tooltip_shows_the_last_status_check_and_never_checked_rows_stay_unknown(self):
        with closing(sqlite3.connect(self.f.path)) as conn:
            conn.execute("UPDATE maximo SET Activo=NULL, Ultima_comprobacion_estado=NULL");conn.commit()
        db.apply_observed_status('1','SAT EXT','2026-03-04T09:05:00')
        with self.f.qt_window() as (w,qt):
            w.show();qt.QApplication.processEvents()
            labels={}
            for row in range(w.table.rowCount()):
                labels[w.table.item(row,1).text()]=(w.table.item(row,0).text(),w.table.item(row,0).toolTip())
            self.assertEqual(labels['1'][0],'✓ Activo en Maximo')
            self.assertIn('Última comprobación: 04/03/2026 09:05',labels['1'][1])
            self.assertEqual(labels['2'][0],'? Estado desconocido')
            self.assertIn('Última comprobación: nunca',labels['2'][1])

    def test_ui_start_failure_releases_pending_operation(self):
        with self.f.qt_window() as (w,qt):
            with patch.object(w,'_credentials_ready',return_value=True),patch.object(w,'_start_task',side_effect=RuntimeError('start failed')):
                w.refresh_selected_information(('1',))
            self.assertFalse(w._manual_information_pending)
            self.assertFalse(w.information_lock.locked());self.assertFalse(w.update_lock.locked())

    def test_context_action_is_available_without_enabling_automatic_enrichment(self):
        from PySide6.QtCore import QPoint
        with self.f.qt_window() as (w,qt):
            w.show();qt.QApplication.processEvents()
            index=w.table.model().index(0,1)
            position=w.table.visualRect(index).center()
            menu=qt.QMenu(w)
            try:
                with patch.object(qt,'QMenu',return_value=menu),patch.object(menu,'exec'),patch.object(w,'refresh_selected_information') as refresh:
                    w.show_context_menu(position)
                    action=next(a for a in menu.actions() if a.text().startswith('Actualizar datos desde Maximo'))
                    self.assertTrue(action.isEnabled());action.trigger()
                self.assertEqual(refresh.call_args.args[0],(w.table.item(0,1).text(),))
            finally:menu.deleteLater()

    def test_context_action_freezes_marked_batch(self):
        with self.f.qt_window() as (w,qt):
            w.show();qt.QApplication.processEvents()
            for row in (0,1):w._workorder_selector._toggle_row(w.table.model().index(row,1),qt.Qt.NoModifier)
            expected=tuple(w.table.item(row,1).text() for row in (0,1))
            position=w.table.visualRect(w.table.model().index(0,1)).center()
            menu=qt.QMenu(w)
            try:
                with patch.object(qt,'QMenu',return_value=menu),patch.object(menu,'exec'),patch.object(w,'refresh_selected_information') as refresh:
                    w.show_context_menu(position)
                    action=next(a for a in menu.actions() if a.text().startswith('Actualizar datos desde Maximo'))
                    self.assertIn('(2 OT)',action.text());action.trigger()
                self.assertEqual(refresh.call_args.args[0],expected)
            finally:menu.deleteLater()

    def test_context_refresh_updates_followup_even_if_both_descriptions_fail(self):
        with closing(sqlite3.connect(self.f.path)) as conn:
            conn.execute("UPDATE maximo SET Activo=0,Seguimiento='DAR SALIDA' WHERE OT='1'");conn.commit()
        self.worker([RuntimeError('fault missing')],[RuntimeError('detail missing')])
        with self.assertLogs(level='WARNING'):
            self.assertEqual(updater.read_workorder_information(limit=None,force_ots=['1']),1)
        with closing(sqlite3.connect(self.f.path)) as conn:
            row=conn.execute("SELECT Seguimiento,Activo,Ultima_comprobacion_estado FROM maximo WHERE OT='1'").fetchone()
        self.assertEqual(row[:2],('CLOSE',0));self.assertIsNotNone(row[2])

    def test_status_failure_does_not_block_description_updates_or_erase_followup(self):
        self.worker(['New fault'],[('New detail','New detail')],status=RuntimeError('status failed'))
        with self.assertLogs(level='WARNING'):
            self.assertEqual(updater.read_workorder_information(limit=None,force_ots=['1']),2)
        with closing(sqlite3.connect(self.f.path)) as conn:
            row=conn.execute("SELECT Seguimiento,Descripcion_averia,Descripcion_detallada_texto FROM maximo WHERE OT='1'").fetchone()
        self.assertEqual(row,('EN TALLER','New fault','New detail'))

    def test_explicit_status_refresh_handles_active_rows_but_never_erases_on_empty(self):
        self.assertTrue(db.apply_observed_status('1','CLOSE'))
        self.assertFalse(db.apply_observed_status('1','  '))
        with closing(sqlite3.connect(self.f.path)) as conn:
            self.assertEqual(conn.execute("SELECT Seguimiento,Activo FROM maximo WHERE OT='1'").fetchone(),('CLOSE',0))

    def test_existing_loaded_ot_is_reused_for_status_without_a_second_search(self):
        import maximo_client as client
        driver=Mock();number=Mock();state=Mock()
        number.get_attribute.return_value='4448382';state.get_attribute.return_value='CLOSE'
        state.is_displayed.return_value=True
        def find(_by,ident):
            if ident=='mx45-tb':return number
            if ident=='mx73-tb':return state
            raise AssertionError('A second navigation must not occur: '+ident)
        driver.find_element.side_effect=find
        with patch.object(client,'wait_for',side_effect=lambda d,condition,*args,**kwargs:condition(d)):
            self.assertEqual(client.read_workorder_status(driver,'4448382',already_loaded=True),'CLOSE')
        number.clear.assert_not_called()

    def test_status_is_not_read_from_a_different_loaded_ot(self):
        import maximo_client as client
        from selenium.common.exceptions import TimeoutException
        driver=Mock();driver.find_element.return_value.get_attribute.return_value='other OT'
        def wait(d,condition,*args,**kwargs):
            self.assertFalse(condition(d));raise TimeoutException('wrong OT')
        with patch.object(client,'wait_for',side_effect=wait),self.assertRaises(TimeoutException):
            client.read_workorder_status(driver,'4448382',already_loaded=True)
        self.assertEqual([c.args[1] for c in driver.find_element.call_args_list],['mx45-tb'])

    def test_partial_batch_error_refreshes_already_saved_followups(self):
        with self.f.qt_window() as (w,qt):
            with patch.object(w,'_credentials_ready',return_value=True),patch.object(w,'_start_task') as start,patch.object(w,'refresh_table') as refresh:
                w.refresh_selected_information(('1','2'))
                failed=start.call_args.args[2]
                failed('remaining detail reads failed')
                refresh.assert_called_once()
                self.assertFalse(w.update_lock.locked())
