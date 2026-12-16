import tests
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch, Mock
import json
import os
import sqlite3
import subprocess
import sys
import time

from tests.test_support import temporary_directory
from tests import test_filters as fixtures
from shared_cache import SharedCache, CacheBusy, CacheUnavailable, exclusive, client_identity
import shared_updater as worker
import updater
import db


class CacheTests(TestCase):
    def setUp(self):
        self.temp = temporary_directory()
        self.root = Path(self.temp.__enter__())
        self.addCleanup(self.temp.__exit__, None, None, None)
        self.share = self.root / 'share'
        self.share.mkdir()
        self.cache = SharedCache(self.share, self.root / 'client1')
        self.identity = {'serial': '001', 'site': 'LAB-BAD'}

    def test_existing_repository_opens_while_initialization_lock_is_held(self):
        with exclusive(self.share / 'repositorio.lock'):
            second = SharedCache(self.share, self.root / 'client2')
        self.assertEqual(second.root, self.cache.root)

    def test_identity_persists_but_distinct_installations_differ(self):
        self.assertEqual(self.cache.client['client_id'], client_identity(self.root/'client1')['client_id'])
        self.assertNotEqual(self.cache.client['client_id'], client_identity(self.root/'client2')['client_id'])

    def test_empty_checked_result_reused_and_identity_mismatch_rejected(self):
        with self.cache.reserve('averias', '1'):
            self.cache.publish('averias', '1', self.identity, {'fault': worker.checked('')})
        self.assertEqual(self.cache.read('averias', '1', self.identity)['fields']['fault']['text'], '')
        self.assertIsNone(self.cache.read('averias', '1', dict(self.identity, serial='other')))

    def test_corrupt_json_and_wrong_schema_ignored(self):
        path = self.cache.path('datos', 'averias', '1', '.json')
        path.write_text('{broken', encoding='utf-8')
        self.assertIsNone(self.cache.read('averias', '1', self.identity))
        path.write_text(json.dumps({'schema': 999}), encoding='utf-8')
        self.assertIsNone(self.cache.read('averias', '1', self.identity))

    def test_expired_status_and_future_timestamp_rejected(self):
        self.cache.publish('estados', '1', self.identity, {'status': worker.checked('CLOSE')})
        path = self.cache.path('datos','estados','1','.json')
        result = json.loads(path.read_text(encoding='utf-8'))
        for delta in (timedelta(days=-2), timedelta(hours=1)):
            result['observed_at'] = (datetime.now(timezone.utc)+delta).isoformat()
            path.write_text(json.dumps(result), encoding='utf-8')
            self.assertIsNone(self.cache.read('estados', '1', self.identity, max_age=86400))

    def test_missing_root_is_not_created(self):
        with self.assertRaises(CacheUnavailable):
            SharedCache(self.root/'absent', self.root/'client2')
        self.assertFalse((self.root/'absent').exists())

    def test_path_traversal_rejected(self):
        with self.assertRaises(ValueError):
            self.cache.path('datos', 'averias', '../other', '.json')

    def test_reservation_excludes_second_process_then_releases(self):
        code = "from shared_cache import exclusive,CacheBusy; import sys\ntry:\n with exclusive(sys.argv[1]): print('acquired')\nexcept CacheBusy: print('busy')"
        path = self.cache.path('reservas','averias','1','.lock')
        with exclusive(path):
            result = subprocess.run([sys.executable,'-c',code,str(path)],capture_output=True,text=True,check=True)
            self.assertEqual(result.stdout.strip(),'busy')
        result = subprocess.run([sys.executable,'-c',code,str(path)],capture_output=True,text=True,check=True)
        self.assertEqual(result.stdout.strip(),'acquired')

    def test_killed_process_releases_lock_without_deleting_file(self):
        path = self.cache.path('reservas','estados','1','.lock')
        code = "from shared_cache import exclusive; import sys,time\nwith exclusive(sys.argv[1]):\n print('ready',flush=True)\n time.sleep(60)"
        process = subprocess.Popen([sys._base_executable,'-c',code,str(path)],stdout=subprocess.PIPE,text=True)
        try:
            self.assertEqual(process.stdout.readline().strip(), 'ready')
            with self.assertRaises(CacheBusy):
                with exclusive(path): pass
        finally:
            process.kill(); process.wait(timeout=10); process.stdout.close()
        deadline = time.monotonic() + 5
        while True:
            try:
                with exclusive(path): pass
                break
            except CacheBusy:
                if time.monotonic() >= deadline: raise
                time.sleep(0.05)
        self.assertTrue(path.exists())


class WorkerTests(TestCase):
    def setUp(self):
        CacheTests.setUp(self)
        self.fixture = fixtures.FilterTests('runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            conn.execute("UPDATE maximo SET Planta='LAB-BAD', Activo=1")
            conn.commit()
        self.patch = patch.object(worker,'open_cache',return_value=self.cache)
        self.patch.start(); self.addCleanup(self.patch.stop)
        self.navigation = self.enterContext(patch.object(updater, 'open_information_record'))
        self.enterContext(patch('shared_cache.enabled', return_value=True))
        self.verify = patch.object(worker,'verify_identity')
        self.verify.start(); self.addCleanup(self.verify.stop)

    def test_cache_hit_never_launches_browser_and_keeps_observation_time(self):
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Ultima_lectura_detallada='2025-01-01', Seguimiento='CLOSE'")
        with closing(sqlite3.connect(self.fixture.path)) as conn, conn:
            conn.execute("UPDATE maximo SET Activo=0, Seguimiento='CLOSE' WHERE OT <> '1'")
        field = worker.checked('shared')
        self.cache.publish('averias','1',self.identity,{'fault':field})
        with patch.object(updater,'_new_background_browser') as launch:
            self.assertEqual(updater.read_workorder_information("full", limit=1),1)
        launch.assert_not_called()
        self.assertEqual(db.get_fault_description('1'),'shared')

    def test_enrichment_reuses_remaining_smb_hits_after_maximo_budget(self):
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Ultima_lectura_detallada='2025-01-01', Seguimiento='CLOSE'")
        for ot in ("1", "2"):   # the batch goes from the most recent OT: 4 is the Maximo visit, 3 has no hit
            self.cache.publish("averias", ot, worker.local_identity(ot), {"fault": worker.checked("SMB")})
        with patch.object(updater, "_new_background_browser", return_value=(Mock(), None)), \
             patch.object(updater, "read_workorder_fault_description", return_value="Maximo") as read:
            self.assertEqual(updater.read_workorder_information("full", limit=1), 3)
        self.assertEqual([call.args[1] for call in read.call_args_list], ["4"])
        self.assertEqual(db.get_fault_description("3"), "")
        self.assertEqual(db.get_fault_description("1"), "SMB")

    def test_reconciliation_reuses_remaining_smb_hits_after_maximo_budget(self):
        with closing(sqlite3.connect(self.fixture.path)) as conn, conn:
            conn.execute("UPDATE maximo SET Activo=0, Seguimiento='DAR SALIDA'")
        for ot in ("1", "2"):   # the batch goes from the most recent OT: 4 is the Maximo visit, 3 has no hit
            self.cache.publish("estados", ot, worker.local_identity(ot), {"status": worker.checked("CLOSE")})
        with patch.object(updater, "_new_background_browser", return_value=(Mock(), None)), \
             patch.object(updater, "read_workorder_status", return_value="CLOSE") as read:
            self.assertEqual(updater.read_workorder_information("status", limit=1), 3)
        self.assertEqual([call.args[1] for call in read.call_args_list], ["4"])
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            self.assertEqual(conn.execute("SELECT Seguimiento FROM maximo WHERE OT='3'").fetchone()[0], "DAR SALIDA")

    def test_full_historical_visit_has_one_reservation_and_one_legacy_compatible_publication(self):
        from shared_history import import_catalogue, stamp
        changed = stamp('2025-03-04T11:23:00')
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Activo=0,Seguimiento='CLOSE' WHERE OT <> '1'")
            conn.execute("UPDATE maximo SET Activo=NULL,Seguimiento='APPR' WHERE OT='1'")
        with patch.object(updater, '_new_background_browser', return_value=(Mock(), None)), \
             patch.object(updater, 'read_workorder_status', return_value='CLOSE') as status, \
             patch.object(updater, 'read_status_change_time', return_value=changed), \
             patch.object(updater, 'read_workorder_fault_description', return_value='Fallo') as fault, \
             patch.object(updater, 'read_workorder_detailed_description', return_value=('Detalle','Detalle')) as detail, \
             patch.object(self.cache, 'reserve', wraps=self.cache.reserve) as reserve, \
             patch.object(self.cache, 'publish_information', wraps=self.cache.publish_information) as publish:
            self.assertEqual(updater.read_workorder_information('full', limit=1), 3)
        self.navigation.assert_called_once()
        reserve.assert_called_once()
        publish.assert_called_once()
        for reader in (status, fault, detail):
            reader.assert_called_once()
            self.assertTrue(reader.call_args.kwargs['already_loaded'])
        states = self.cache.read('estados', '1', self.identity)
        data = self.cache.read('averias', '1', self.identity)
        self.assertEqual(states['consultation_id'], data['consultation_id'])
        self.assertEqual(set(data['fields']), {'fault', 'detail'})
        self.assertEqual(states['fields']['status']['changed_at'], changed)
        record = json.loads((self.share/'catalogo/aportes/1.json').read_text(encoding='utf-8'))
        self.assertEqual(record['fields']['Seguimiento']['changed_at'], changed)
        self.assertEqual(record['readings']['fault']['text'], 'Fallo')
        self.assertEqual(record['readings']['detail']['text'], 'Detalle')
        with closing(db.get_connection()) as conn, conn:
            row = conn.execute("SELECT Activo,Fecha_cambio_estado,Ultima_comprobacion_estado,Descripcion_averia,"
                               "Descripcion_detallada_texto FROM maximo WHERE OT='1'").fetchone()
            self.assertEqual(row[:2], (0, '2025-03-04T11:23:00'))
            self.assertEqual(stamp(row[2]), states['fields']['status']['observed_at'])
            self.assertEqual(row[3:], ('Fallo', 'Detalle'))
        with patch.object(db, 'get_connection', side_effect=lambda: sqlite3.connect(self.root/'peer.db')):
            db.init_db()
            with closing(db.get_connection()) as conn:
                import_catalogue(conn, {'generation':'test', 'records':[record]})
                self.assertEqual(conn.execute("SELECT Fecha_cambio_estado FROM maximo").fetchone()[0], row[1])

    def test_shared_network_failure_interrupts_batch_and_releases_reservation(self):
        from login_guard import ConnectionHealth, MaximoNetworkError
        self.navigation.side_effect = updater.WebDriverException('net::ERR_INTERNET_DISCONNECTED')
        with patch('login_guard.connection_health', ConnectionHealth()), \
             patch.object(updater, '_new_background_browser', return_value=(Mock(), None)):
            with self.assertRaises(MaximoNetworkError):
                updater.read_workorder_information('full', limit=2)
        self.navigation.assert_called_once()
        with self.cache.reserve(('averias', 'estados'), '1'):
            self.assertIsNone(self.cache.read('averias', '1', self.identity))

    def test_one_failed_cached_write_does_not_skip_the_next_order(self):
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Activo=NULL,Seguimiento='APPR' WHERE OT IN ('1','2')")
        for ot in ('1', '2'):
            self.cache.publish('estados', ot, worker.local_identity(ot), {'status':worker.checked('ISSUE')})
        save = db.apply_reconciled_status

        def persist(ot, *args, **kwargs):
            if ot == '1':
                raise sqlite3.OperationalError('locked')
            return save(ot, *args, **kwargs)

        with patch.object(updater, 'apply_reconciled_status', side_effect=persist), \
             patch.object(updater, '_new_background_browser') as launch, self.assertLogs(level='WARNING') as log:
            self.assertEqual(updater.read_workorder_information('status'), 1)
        launch.assert_not_called()
        self.assertIn('OT 1', log.output[0])
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute("SELECT Seguimiento FROM maximo WHERE OT='2'").fetchone()[0], 'ISSUE')

    def test_partial_cache_reuses_status_and_empty_fault_and_only_reads_detail(self):
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Activo=0,Seguimiento='CLOSE' WHERE OT <> '1'")
            conn.execute("UPDATE maximo SET Activo=0,Seguimiento='APPR' WHERE OT='1'")
        field = worker.checked("ISSUE")
        empty = worker.checked("")
        self.cache.publish('estados', '1', self.identity, {'status':field})
        self.cache.publish('averias', '1', self.identity, {'fault':empty})
        with patch.object(updater, '_new_background_browser', return_value=(Mock(), None)), \
             patch.object(updater, 'read_workorder_status') as status, \
             patch.object(updater, 'read_workorder_fault_description') as fault, \
             patch.object(updater, 'read_workorder_detailed_description', return_value=('Texto','Texto')) as detail:
            self.assertEqual(updater.read_workorder_information('full', limit=1), 3)
        self.navigation.assert_called_once()
        detail.assert_called_once()
        status.assert_not_called()
        fault.assert_not_called()
        self.assertEqual(self.cache.read('estados','1',self.identity)['fields']['status'], field)
        self.assertEqual(self.cache.read('averias','1',self.identity)['fields']['fault'], empty)

    def test_full_reservation_respects_both_legacy_locks(self):
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Activo=0,Seguimiento='CLOSE'")
            conn.execute("UPDATE maximo SET Seguimiento='APPR' WHERE OT='1'")
        for category in ('averias', 'estados'):
            with self.cache.reserve(category, '1'), patch.object(updater, '_new_background_browser') as launch:
                self.assertEqual(updater.read_workorder_information('full', limit=1), 0)
                launch.assert_not_called()
        self.assertEqual(db.information_counts('full'), (1, 0))

    def test_failed_shared_batch_does_not_starve_later_orders(self):
        with closing(db.get_connection()) as conn, conn:
            conn.executemany("INSERT INTO maximo (OT, Nº_de_serie, Planta, Seguimiento) "
                             "VALUES (?, ?, 'LAB-BAD', 'ISSUE')", [(ot, 'S'+ot) for ot in '56789'] + [('90', 'S90')])
        with patch.object(updater, '_new_background_browser', return_value=(Mock(), None)), \
             patch.object(updater, 'read_workorder_status',
                          side_effect=[RuntimeError('missing'), ' ', 'CAN']) as read, \
             patch.object(worker, 'verify_identity', side_effect=[None, None] + [ValueError('serial')] * 3 + [None]):
            with self.assertLogs(level='WARNING'):
                self.assertEqual(updater.read_workorder_information("status", limit=5), 0)
            self.assertEqual(db.inactive_tracking_candidates(), [('5', 'ISSUE')])   # most recent first: 90, 9, 8, 7, 6
            self.assertEqual(updater.read_workorder_information("status", limit=5), 1)
            self.assertEqual([call.args[1] for call in self.navigation.call_args_list], ['90', '9', '8', '7', '6', '5'])
            self.assertEqual([call.args[1] for call in read.call_args_list], ['90', '9', '5'])
        self.assertEqual([p.stem for p in (self.share/'catalogo/aportes').glob('*.json')], ['5'])
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM maximo WHERE Ultimo_intento_estado IS NOT NULL "
                                          "AND Ultima_comprobacion_estado IS NULL AND Activo IS NULL").fetchone()[0], 5)

    def test_reserved_and_paused_orders_are_not_failed_attempts(self):
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Activo=0, Seguimiento='APPR' WHERE OT IN ('1','2')")
        with self.cache.reserve('estados', '2'), \
             patch.object(updater, '_new_background_browser', return_value=(Mock(), None)), \
             patch.object(updater, 'read_workorder_status', side_effect=updater.MaximoConnectionPaused('paused')):
            self.assertEqual(updater.read_workorder_information("status", limit=1), 0)
        self.assertEqual(db.inactive_tracking_candidates(), [('2', 'APPR'), ('1', 'APPR')])

    def test_unknown_backlog_limits_maximo_and_skips_missing_cache_files(self):
        with closing(sqlite3.connect(self.fixture.path)) as conn, conn:
            conn.executemany("INSERT INTO maximo (OT, Nº_de_serie, Planta, Seguimiento) "
                             "VALUES (?, ?, 'LAB-BAD', 'ISSUE')", [(str(i), 'S'+str(i)) for i in range(1000, 1570)])
        self.assertEqual(db.inactive_tracking_candidate_count(), 570)
        with patch.object(updater, "_new_background_browser", return_value=(Mock(), None)), \
             patch.object(updater, "read_workorder_status", return_value="ISSUE") as read, \
             patch.object(self.cache, "read", wraps=self.cache.read) as cached:
            self.assertEqual(updater.read_workorder_information("status", limit=5), 5)  # stored reads, even unchanged
            self.assertEqual(read.call_count, 5)
            self.assertEqual(cached.call_count, 10)  # One probe and one under reservation per OT.
            self.assertEqual(db.inactive_tracking_candidate_count(), 565)
            self.assertEqual(updater.read_workorder_information("status", limit=5), 5)
            self.assertEqual([call.args[1] for call in read.call_args_list], [str(i) for i in range(1569, 1559, -1)])   # most recent first
        self.assertEqual(db.inactive_tracking_candidate_count(), 560)
        paths = list((self.share/'catalogo/aportes').glob('*.json'))
        self.assertEqual(len(paths), 10)
        state = self.cache.read('estados', '1569', worker.local_identity('1569'))['fields']['status']
        record = json.loads((self.share/'catalogo/aportes/1569.json').read_text(encoding='utf-8'))
        self.assertEqual(record['fields']['Seguimiento']['observed_at'], state['observed_at'])

    def test_second_client_reuses_first_query(self):
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Ultima_lectura_detallada='2025-01-01', Seguimiento='CLOSE'")
        with closing(sqlite3.connect(self.fixture.path)) as conn, conn:
            conn.execute("UPDATE maximo SET Activo=0, Seguimiento='CLOSE' WHERE OT <> '1'")
        with patch.object(updater,'_new_background_browser',return_value=(Mock(),None)) as launch, patch.object(updater,'_close_background_browser'), patch.object(updater,'read_workorder_fault_description',return_value='Maximo result') as read:
            self.assertEqual(updater.read_workorder_information("full", limit=1),1)
            # Simulate another local database missing this field.
            with closing(sqlite3.connect(self.fixture.path)) as conn:
                conn.execute("UPDATE maximo SET Ultima_lectura_averia=NULL,Ultimo_intento_averia=NULL WHERE OT='1'")
                conn.commit()
            self.assertEqual(updater.read_workorder_information("full", limit=1),1)
            self.assertEqual(read.call_count,1)
            self.assertEqual(launch.call_count,1)

    def test_reserved_ot_does_not_query_or_mark_read(self):
        with closing(sqlite3.connect(self.fixture.path)) as conn, conn:
            conn.execute("UPDATE maximo SET Activo=0, Seguimiento='CLOSE' WHERE OT <> '1'")
        with self.cache.reserve('averias','1'), patch.object(updater,'_new_background_browser') as launch:
            self.assertEqual(updater.read_workorder_information("full", limit=1),0)
        launch.assert_not_called()
        self.assertIn('1',db.fault_description_candidates())

    def test_failed_detail_does_not_publish_empty_or_discard_fault(self):
        with patch.object(updater,'_new_background_browser',return_value=(Mock(),None)), patch.object(updater,'_close_background_browser'), patch.object(updater,'read_workorder_fault_description',return_value='Valid fault'), patch.object(updater,'read_workorder_detailed_description',side_effect=RuntimeError('timeout')):
            self.assertEqual(updater.read_workorder_information("full", limit=1),1)
        fields=self.cache.read('averias','4',worker.local_identity('4'))['fields']   # the most recent OT goes first
        self.assertEqual(set(fields),{'fault'})
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            self.assertIsNone(conn.execute("SELECT Ultima_lectura_detallada FROM maximo WHERE OT='4'").fetchone()[0])

    def test_offline_share_reads_directly_from_maximo(self):
        # With no shared folder at all the batch goes on against Maximo (see test_shared_failover).
        with patch.object(worker,'open_cache',side_effect=CacheUnavailable('offline')), patch.object(updater,'_new_background_browser',return_value=(Mock(),None)) as launch, patch.object(updater,'_close_background_browser'), patch.object(updater,'read_workorder_fault_description',return_value='Direct'):
            updater.read_workorder_information("full", limit=1)
        launch.assert_called_once()
        self.assertEqual(db.get_fault_description('4'),'Direct')
        with closing(db.get_connection()) as conn:
            queued = {key for key, in conn.execute("SELECT key FROM shared_history_state WHERE key GLOB 'informacion:*'")}
        self.assertIn('informacion:4:fault', queued)   # published when a folder comes back

    def test_reconciled_close_reused_without_browser(self):
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            conn.execute("UPDATE maximo SET Activo=0,Seguimiento='DAR SALIDA' WHERE OT='1'");conn.commit()
        field = worker.checked('CLOSE')
        self.cache.publish('estados','1',self.identity,{'status':field})
        with patch.object(updater,'_new_background_browser') as launch:
            self.assertEqual(updater.read_workorder_information("status", limit=1),1)
        launch.assert_not_called()
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            self.assertEqual(conn.execute("SELECT Seguimiento FROM maximo WHERE OT='1'").fetchone()[0],'CLOSE')

        record = json.loads((self.share/'catalogo/aportes/1.json').read_text(encoding='utf-8'))
        self.assertEqual(record['fields']['Seguimiento']['observed_at'], field['observed_at'])
        self.assertEqual(record['fields']['Seguimiento']['value'], 'CLOSE')

    def test_not_found_never_publishes_close(self):
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            conn.execute("UPDATE maximo SET Activo=0,Seguimiento='DAR SALIDA' WHERE OT='1'");conn.commit()
        with patch.object(updater,'_new_background_browser',return_value=(Mock(),None)), patch.object(updater,'_close_background_browser'), patch.object(updater,'read_workorder_status',side_effect=RuntimeError('not found')):
            self.assertEqual(updater.read_workorder_information("status", limit=1),0)
        self.assertIsNone(self.cache.read('estados','1',self.identity))

    def test_manual_refresh_uses_the_shared_pipeline_but_never_the_cached_result(self):
        # See tests/test_manual_information for the full matrix.
        self.cache.publish('averias','1',self.identity,{'fault':worker.checked('cached')})
        with patch.object(updater,'_new_background_browser',return_value=(Mock(),None)), patch.object(updater,'_close_background_browser'), patch.object(updater,'read_workorder_fault_description',return_value='manual'), patch.object(updater,'read_workorder_status',return_value='APPR'), patch.object(updater,'read_workorder_detailed_description',return_value=('','')):
            updater.read_workorder_information(force_ots=['1'])
        self.assertEqual(db.get_fault_description('1'),'manual')
        self.assertEqual(self.cache.read('averias','1',self.identity)['fields']['fault']['text'],'manual')

    def test_identity_mismatch_never_publishes_or_updates_local(self):
        with patch.object(updater,'_new_background_browser',return_value=(Mock(),None)), patch.object(updater,'_close_background_browser'), patch.object(updater,'read_workorder_fault_description',return_value='wrong machine'), patch.object(worker,'verify_identity',side_effect=ValueError('wrong serial')):
            self.assertEqual(updater.read_workorder_information("full", limit=1),0)
        self.assertIsNone(self.cache.read('averias','1',self.identity))
        self.assertEqual(db.get_fault_description('1'),'')

    def test_cancelled_before_start_never_opens_browser(self):
        from threading import Event
        cancelled = Event(); cancelled.set()
        with patch.object(updater,'_new_background_browser') as launch:
            self.assertEqual(updater.read_workorder_information("full", limit=1, cancel_event=cancelled),0)
        launch.assert_not_called()
