import tests
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import Mock, patch
import pandas as pd
import db
from shared_cache import SharedCache, atomic_json, exclusive
from shared_history import (consolidate, import_catalogue, publish_catalogue, read_catalogue, seed_readings,
                            contribution_root, flush_reconciliations, stamp, sync_contributions, sync_local)
from tests.test_support import temporary_directory


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = temporary_directory()
        self.root = Path(self.temp.__enter__())
        self.addCleanup(self.temp.__exit__, None, None, None)
        self.path = self.root/'local.db'
        self.patch = patch.object(db, 'get_connection', side_effect=lambda: sqlite3.connect(self.path))
        self.patch.start(); self.addCleanup(self.patch.stop)
        backup = patch.object(db, 'BACKUP_DIR', self.root/'backups')
        backup.start(); self.addCleanup(backup.stop)
        db.init_db()
        with closing(sqlite3.connect(self.path)) as conn:
            for ot in ('1','2'):
                conn.execute('INSERT INTO maximo (OT,Nº_de_serie,Planta,Seguimiento,Descripcion_averia,Ultima_lectura_averia) VALUES (?,?,?,?,?,?)',
                             (ot,'serial'+ot,'LAB-BAD','DAR SALIDA','old','2026-01-01 10:00:00'))
            conn.commit()
        self.records, _ = consolidate([{'id':'one','snapshot':str(self.path)}])
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute('DELETE FROM maximo'); conn.commit()
        self.payload = {'generation':'a'*32,'records':self.records}

    def test_bad_optional_dates_do_not_discard_catalogue_or_state_updates(self):
        from types import SimpleNamespace
        from shared_cache import utc_now
        from shared_workflow import SCOPE, sync_states

        invalid = ('0001-01-01T00:00:00+00:00', '1969-12-31T23:59:59+00:00')
        for record, value in zip(self.records, invalid):
            record['fields']['Seguimiento']['changed_at'] = value
        with closing(db.get_connection()) as conn:
            self.assertEqual(import_catalogue(conn, self.payload)['inserted'], 2)
            rows = conn.execute('SELECT Seguimiento,Fecha_cambio_estado FROM maximo')
            self.assertEqual([tuple(row) for row in rows], [('DAR SALIDA', None)] * 2)

        folder = self.root / 'cambios-estado'
        folder.mkdir()
        for ot, value in zip(('1', '2'), invalid):
            atomic_json(folder / (ot + '.json'), dict(schema=1, scope=SCOPE, ot=ot, serial='serial'+ot,
                        status='ISSUE', observed_at=utc_now(), changed_at=value))
        with patch('shared_workflow.enabled', return_value=True), patch('shared_workflow._seen_events', {}):
            self.assertEqual(sync_states(SimpleNamespace(root=self.root)), 2)
        with closing(db.get_connection()) as conn:
            rows = conn.execute('SELECT Seguimiento,Fecha_cambio_estado FROM maximo')
            self.assertEqual(rows.fetchall(), [('ISSUE', None)] * 2)

    def test_unrepresentable_local_time_is_ignored(self):
        from shared_history import usable
        date = '2025-01-01T00:00:00+00:00'
        for error in (OSError, OverflowError, ValueError):
            with self.subTest(error=error), patch('shared_history.parse_time', side_effect=error):
                self.assertEqual(usable(date), '')
            with self.subTest(error=error), patch('db.datetime') as clock:
                connection = Mock(spec=sqlite3.Connection)
                clock.fromisoformat.return_value.astimezone.side_effect = error
                db.save_status_change_time(connection, '1', date)
                clock.fromisoformat.return_value.astimezone.assert_called_once()
                connection.execute.assert_not_called()

    def test_import_idempotent_and_export_does_not_inactivate_unseen_history(self):
        with closing(db.get_connection()) as conn:
            self.assertEqual(import_catalogue(conn,self.payload)['inserted'],2)
            self.assertEqual(import_catalogue(conn,self.payload)['inserted'],0)
        db.update_database_from_df(pd.DataFrame([['1','Equipo','serial1','2026-01-01','TMB','REP','EN TALLER','LAB-BAD']]))
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute('SELECT OT,Activo FROM maximo ORDER BY OT').fetchall(), [('1',1),('2',None)])
            self.assertEqual(conn.execute('SELECT ot FROM shared_history_imports').fetchall(), [('2',)])

    def test_newer_local_read_and_status_win_and_identity_conflict_skipped(self):
        with closing(db.get_connection()) as conn:
            conn.execute('INSERT INTO maximo (OT,Nº_de_serie,Planta,Seguimiento,Descripcion_averia,Ultima_lectura_averia) VALUES (?,?,?,?,?,?)',
                         ('1','serial1','LAB-BAD','CLOSE','new','2026-02-01 10:00:00'))
            conn.execute('INSERT INTO maximo (OT,Nº_de_serie,Planta) VALUES (?,?,?)', ('2','different','LAB-BAD'))
            conn.commit()
            self.assertEqual(import_catalogue(conn,self.payload)['conflicts'],1)
            self.assertEqual(tuple(conn.execute('SELECT Seguimiento,Descripcion_averia FROM maximo WHERE OT="1"').fetchone()),('CLOSE','new'))

    def test_catalogue_hash_and_only_checked_readings_seeded(self):
        share=self.root/'share'; share.mkdir()
        cache=SharedCache(share,self.root/'client')
        self.assertEqual(seed_readings(cache,self.records)['published'],2)
        self.assertEqual(seed_readings(cache,self.records)['published'],0)
        self.assertFalse(list((share/'datos/maximo-indra/LAB-BAD/estados').glob('*.json')))
        saved=cache.read('averias','1',self.records[0]['identity'])
        self.assertEqual(saved['fields']['fault']['observed_at'],self.records[0]['readings']['fault']['observed_at'])
        gen=publish_catalogue(share,self.records,{})
        self.assertEqual(len(read_catalogue(share)['records']),2)
        (share/'catalogo/versiones'/gen/'catalogo.json').write_text('{}')
        with self.assertRaises(ValueError): read_catalogue(share)

    def test_checked_empty_is_not_missing(self):
        self.records[0]['readings']['fault']['text']=''
        with closing(db.get_connection()) as conn:
            import_catalogue(conn,self.payload)
            row=conn.execute('SELECT Descripcion_averia,Ultima_lectura_averia FROM maximo WHERE OT="1"').fetchone()
            self.assertEqual(row[0],''); self.assertTrue(row[1])

    def test_only_newer_dated_status_updates_unknown_rows(self):
        older = '2025-01-01T10:00:00'
        newer = '2025-01-03T10:00:00.123456'
        for record in self.records:
            record['fields']['Seguimiento'].update(value=' can ', observed_at=stamp(newer))
        with closing(db.get_connection()) as conn:
            conn.executemany("INSERT INTO maximo (OT,Seguimiento,Ultima_comprobacion_estado,Ultima_vez_visto) "
                             "VALUES (?, 'APPR', ?, ?)", [('1', older, newer), ('2', newer, older)])
            conn.commit()
            import_catalogue(conn, self.payload)
            self.assertEqual([tuple(row) for row in conn.execute('SELECT Seguimiento,Activo FROM maximo')],
                             [('APPR', None), ('APPR', None)])
            self.records[0]['fields']['Seguimiento']['observed_at'] = '2099-01-01T00:00:00Z'
            self.records[1]['fields']['Seguimiento']['observed_at'] = 'invalid'
            import_catalogue(conn, self.payload)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM maximo WHERE Seguimiento='APPR'").fetchone()[0], 2)
            for record in self.records:
                record['fields']['Seguimiento']['observed_at'] = stamp('2025-01-03T10:00:00.123457')
            self.records[0]['fields']['Seguimiento']['value'] = 'INPRG'
            import_catalogue(conn, self.payload)
            self.assertEqual([tuple(row) for row in conn.execute(
                'SELECT Seguimiento,Activo,Ultima_comprobacion_estado FROM maximo ORDER BY OT')],
                [('INPRG', None, '2025-01-03T10:00:00.123457'), ('can', 0, '2025-01-03T10:00:00.123457')])
            conn.execute("UPDATE maximo SET Activo=1, Seguimiento='' WHERE OT='1'")
            for record in self.records:
                record['fields']['Seguimiento'].update(value='CLOSE', observed_at=stamp('2025-01-04'))
            import_catalogue(conn, self.payload)
            self.assertEqual([tuple(row) for row in conn.execute('SELECT Seguimiento,Activo FROM maximo ORDER BY OT')],
                             [('', 1), ('can', 0)])

    def test_direct_reads_from_baseline_reach_a_second_client_and_keep_timestamp(self):
        import updater
        cache = SharedCache(self.root, self.root/'first')
        publish_catalogue(self.root, self.records, {})
        self.assertEqual(sync_local(self.root)['inserted'], 2)
        with patch('shared_cache.enabled', return_value=False), patch.object(updater, 'open_information_record'), \
             patch.object(updater, 'create_edge_profile'), \
             patch.object(updater, 'setup_driver'), patch.object(updater, 'login'), \
             patch.object(updater, 'open_workorders_app'), patch.object(updater, 'cleanup_edge_profile'), \
             patch.object(updater, 'read_workorder_status', side_effect=['ISSUE', 'CLOSE']):   # OT 2 is read before OT 1 (most recent first)
            self.assertEqual(updater.read_workorder_information(), 2)
        with closing(db.get_connection()) as conn:
            local = conn.execute('SELECT Seguimiento,Activo,Ultima_comprobacion_estado FROM maximo ORDER BY OT').fetchall()
        self.assertEqual([r[:2] for r in local], [('CLOSE', 0), ('ISSUE', 1)])
        sync_contributions(cache)
        self.path = self.root/'second.db'
        db.init_db()
        second = SharedCache(self.root, self.root/'second')
        self.assertEqual(sync_local(self.root)['inserted'], 2)
        self.assertEqual(sync_contributions(second)['inserted'], 0)
        with closing(db.get_connection()) as conn:
            received = conn.execute(
                'SELECT Seguimiento,Activo,Ultima_comprobacion_estado FROM maximo ORDER BY OT').fetchall()
        # Status and timestamp travel; presence is only resolved by this client's own read (or a closure).
        self.assertEqual([(r[0], r[2]) for r in received], [(r[0], r[2]) for r in local])
        self.assertEqual([r[1] for r in received], [0, None])
        self.assertEqual(db.inactive_tracking_candidates(), [])

    def test_base_and_contribution_compare_dates_before_terminal_transition(self):
        for record in self.records:
            record['fields']['Seguimiento'].update(value='CLOSE', observed_at=stamp('2025-03-02'))
        publish_catalogue(self.root, self.records, {})
        folder = self.root/'catalogo/aportes'
        folder.mkdir()
        for record, date in zip(self.records, ['2025-03-03', '2025-03-01']):
            record['fields']['Seguimiento'].update(value='APPR', observed_at=stamp(date))
            atomic_json(folder/(record['ot']+'.json'), record)
        sync_local(self.root)
        sync_contributions(SharedCache(self.root, self.root/'client'))
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute("SELECT Seguimiento,Activo FROM maximo ORDER BY OT").fetchall(),
                             [('APPR', None), ('CLOSE', 0)])

    def test_persistent_conflicts_expire_once_without_changing_shared_or_local_orders(self):
        cache = SharedCache(self.root, self.root/'client')
        folder = self.root/'catalogo/aportes'
        folder.mkdir(parents=True)
        conflict = self.records[0]
        conflict['identity']['serial'] = conflict['fields']['Nº_de_serie']['value'] = 'another'
        atomic_json(folder/'1.json', conflict)
        atomic_json(folder/'2.json', {'ot': 'wrong'})
        with closing(db.get_connection()) as conn, conn:
            conn.executemany("INSERT INTO maximo (OT, Nº_de_serie, Planta, Seguimiento) "
                             "VALUES (?, ?, 'LAB-BAD', 'ISSUE')", [(ot, 'S'+ot) for ot in '12345678'])
        for ot in '12345678':
            destination = 'previous' if ot == '5' else contribution_root(cache)
            self.assertTrue(db.apply_reconciled_status(ot, 'CLOSE', contribution_root=destination))
        with closing(db.get_connection()) as conn, conn:
            conn.execute("DELETE FROM maximo WHERE OT='3'")  # simulate a missing local row
            conn.execute("UPDATE maximo SET Nº_de_serie='other' WHERE OT='4'")
            conn.execute("UPDATE maximo SET Seguimiento='CAN' WHERE OT='6'")
            conn.execute("UPDATE shared_history_state SET key='reconcile:99:' WHERE key GLOB 'reconcile:7:*'")
            conn.execute("INSERT INTO shared_history_state VALUES ('reconcile:9:', '{broken')")
        with self.assertLogs(level='WARNING') as logs:
            flush_reconciliations(cache)
            with closing(db.get_connection()) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM shared_history_state "
                                              "WHERE key GLOB 'reconcile:*'").fetchone()[0], 7)
            for _ in range(4):
                flush_reconciliations(cache)
        self.assertEqual(len(logs.records), 8)
        self.assertTrue(all(not log.exc_info for log in logs.records))
        self.assertEqual({path.stem for path in folder.glob('*.json')}, {'1', '2', '8'})
        self.assertEqual(json.loads((folder/'1.json').read_text(encoding='utf-8')), conflict)
        self.assertEqual(json.loads((folder/'2.json').read_text(encoding='utf-8')), {'ot': 'wrong'})
        with closing(db.get_connection()) as conn:
            self.assertIsNone(conn.execute("SELECT key FROM shared_history_state WHERE key GLOB 'reconcile:*'").fetchone())
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM maximo').fetchone()[0], 7)

    def test_io_errors_do_not_exhaust_conflict_retries_or_repeat_warnings(self):
        cache = SharedCache(self.root, self.root/'client')
        with closing(db.get_connection()) as conn:
            import_catalogue(conn, self.payload)
        self.assertTrue(db.apply_reconciled_status('1', 'CAN'))
        with patch('shared_workflow._read', side_effect=OSError('offline')), self.assertLogs(level='WARNING') as logs:
            for _ in range(5):
                flush_reconciliations(cache)
        self.assertEqual(len(logs.records), 1)
        flush_reconciliations(cache)
        self.assertEqual(json.loads((self.root/'catalogo/aportes/1.json').read_text(encoding='utf-8'))
                         ['fields']['Seguimiento']['value'], 'CAN')

    def test_unreadable_contribution_does_not_abort_baseline_generation(self):
        import shared_workflow
        generation = publish_catalogue(self.root, self.records, {})
        folder = self.root/'catalogo/aportes'
        folder.mkdir()
        for record in self.records:
            record['fields']['Seguimiento'].update(value='CAN', observed_at=stamp('2025-03-03'))
            atomic_json(folder/(record['ot']+'.json'), record)
        read = shared_workflow._read
        def read_except_first(path):
            if path.name == '1.json':
                raise PermissionError('unreadable')
            return read(path)
        with patch('shared_workflow._read', side_effect=read_except_first), self.assertLogs(level='WARNING'):
            self.assertEqual(sync_local(self.root)['inserted'], 2)
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute("SELECT Seguimiento FROM maximo ORDER BY OT").fetchall(),
                             [('DAR SALIDA',), ('CAN',)])
            self.assertEqual(conn.execute("SELECT value FROM shared_history_state WHERE key='generation'").fetchone()[0],
                             generation)
        sync_contributions(SharedCache(self.root, self.root/'client'))
        self.assertTrue(db.is_inactive_record('1'))

    def test_locked_contribution_retries_and_delayed_older_client_preserves_newer_status(self):
        first = SharedCache(self.root, self.root/'first')
        second = SharedCache(self.root, self.root/'second')
        folder = self.root/'catalogo/aportes'
        folder.mkdir(parents=True)
        path = folder/'1.json'
        atomic_json(path, self.records[0])
        with closing(db.get_connection()) as conn:
            import_catalogue(conn, self.payload)
        self.assertTrue(db.apply_reconciled_status('1', 'ISSUE', '2025-02-01', contribution_root=contribution_root(first)))
        with exclusive(path.with_suffix('.lock')):
            flush_reconciliations(first)
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['fields']['Seguimiento']['value'], 'DAR SALIDA')
        old_db = self.path
        self.path = self.root/'second.db'
        db.init_db()
        with closing(db.get_connection()) as conn:
            import_catalogue(conn, self.payload)
        self.assertTrue(db.apply_reconciled_status('1', 'CLOSE', '2025-02-02', contribution_root=contribution_root(second)))
        flush_reconciliations(second)
        self.path = old_db
        sync_contributions(first)
        record = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(record['readings'], self.records[0]['readings'])
        self.assertEqual(record['fields']['Seguimiento']['value'], 'CLOSE')
        self.assertEqual(record['fields']['Seguimiento']['observed_at'], stamp('2025-02-02'))
        with closing(db.get_connection()) as conn:
            # The shared file keeps the newest status. This client's row was resolved by its own read,
            # so only a snapshot of unknown rows adopts shared states (decision pending for newer closures).
            self.assertEqual(conn.execute("SELECT Seguimiento,Activo FROM maximo WHERE OT='1'").fetchone(), ('ISSUE', 1))
            self.assertIsNone(conn.execute("SELECT key FROM shared_history_state WHERE key LIKE 'reconcile:%'").fetchone())
