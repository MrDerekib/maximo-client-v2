import tests
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch
import pandas as pd
import db
from shared_history import import_catalogue
from tests.test_support import temporary_directory

SEEN = datetime(2026, 1, 15, 10)


def record(ot, tracking, seen=SEEN.isoformat()):
    fields = {'Nº_de_serie': 'S' + ot, 'Planta': 'LAB-BAD', 'Seguimiento': tracking, 'Cliente': 'TMB'}
    if seen:
        fields['Ultima_vez_visto'] = seen
    return {'ot': ot, 'identity': {'serial': 'S' + ot, 'site': 'LAB-BAD'}, 'readings': {},
            'fields': {key: {'value': value} for key, value in fields.items()}}


class ClosedUnknownInactiveTests(unittest.TestCase):
    def setUp(self):
        temp = temporary_directory()
        self.root = Path(temp.__enter__())
        self.addCleanup(temp.__exit__, None, None, None)
        self.path = self.root / 'local.db'
        for patcher in (patch.object(db, 'get_connection', side_effect=lambda: sqlite3.connect(self.path)),
                        patch.object(db, 'BACKUP_DIR', self.root / 'backups')):
            patcher.start()
            self.addCleanup(patcher.stop)
        db.init_db()

    def rows(self):
        with closing(db.get_connection()) as conn:
            return dict((ot, row) for ot, *row in conn.execute(
                'SELECT OT, Activo, Inactivo_desde FROM maximo'))

    def test_import_resolves_only_close_and_can_in_any_spelling(self):
        payload = {'generation': 'a' * 32, 'records': [
            record('1', 'CLOSE'), record('2', ' can '), record('3', 'Close '), record('4', 'EN TALLER'),
            record('5', 'CLOSED'), record('6', ''), record('7', 'CLOSE', seen=None)]}
        with closing(db.get_connection()) as conn:
            self.assertEqual(import_catalogue(conn, payload)['inserted'], 7)
        self.assertEqual(self.rows(), {'1': [0, None], '2': [0, None], '3': [0, None], '4': [None, None],
                                       '5': [None, None], '6': [None, None], '7': [0, None]})
        with closing(db.get_connection()) as conn:  # still tracked as history: the export decides later
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM shared_history_imports').fetchone()[0], 7)

    def test_local_listed_or_inactive_rows_and_identity_conflicts_are_not_touched(self):
        with closing(db.get_connection()) as conn:
            conn.executemany('INSERT INTO maximo (OT,Nº_de_serie,Planta,Seguimiento,Activo) VALUES (?,?,?,?,?)', [
                ('1', 'S1', 'LAB-BAD', 'CLOSE', 1), ('2', 'S2', 'LAB-BAD', 'CLOSE', 0),
                ('3', 'other', 'LAB-BAD', 'CLOSE', None)])
            conn.commit()
            payload = {'generation': 'a' * 32, 'records': [record(ot, 'CLOSE') for ot in '123']}
            self.assertEqual(import_catalogue(conn, payload)['conflicts'], 1)
        self.assertEqual(self.rows(), {'1': [1, None], '2': [0, None], '3': [None, None]})

    def test_listing_still_reactivates_and_leaves_history(self):
        with closing(db.get_connection()) as conn:
            import_catalogue(conn, {'generation': 'a' * 32, 'records': [record('1', 'CLOSE'), record('2', 'CAN')]})
        db.update_database_from_df(pd.DataFrame([['1', 'Equipo', 'S1', '2026-01-01', 'TMB', 'REP', 'CLOSE', 'LAB-BAD']]))
        self.assertEqual(self.rows(), {'1': [1, None], '2': [0, None]})
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute('SELECT ot FROM shared_history_imports').fetchall(), [('2',)])

    def test_grace_uses_last_seen_and_hides_rows_without_a_date(self):
        payload = {'generation': 'a' * 32, 'records': [record('1', 'CLOSE'), record('2', 'CAN', seen=None)]}
        with closing(db.get_connection()) as conn:
            import_catalogue(conn, payload)
        ots = lambda hours: {row[0] for row in db.fetch_data('', 'OT', 'Todos', inactive_hours=hours)}
        self.assertEqual(ots(None), {'1', '2'})
        self.assertEqual(ots(0), set())
        with patch('time.time', return_value=SEEN.timestamp() + 1800):
            self.assertEqual(ots(1), {'1'})
        with patch('time.time', return_value=SEEN.timestamp() + 3601):
            self.assertEqual(ots(1), set())

    def test_migration_resolves_existing_rows_once_and_does_not_rescan_on_every_open(self):
        with closing(db.get_connection()) as conn:
            conn.executemany('INSERT INTO maximo (OT,Seguimiento,Activo,Ultima_vez_visto) VALUES (?,?,?,?)', [
                ('1', 'CLOSE', None, None), ('2', 'can', None, SEEN.isoformat()), ('3', 'CLOSE ', None, None),
                ('4', 'EN TALLER', None, None), ('5', 'CLOSE', 1, 'x'), ('6', 'CAN', 0, 'x'),
                ('7', None, None, None)])
            conn.execute("DELETE FROM client_migrations WHERE name='closed_unknown_inactive_v1'")
            conn.commit()
        db.init_db()
        expected = {'1': [0, None], '2': [0, None], '3': [0, None], '4': [None, None],
                    '5': [1, None], '6': [0, None], '7': [None, None]}
        self.assertEqual(self.rows(), expected)
        with closing(db.get_connection()) as conn:  # a later decision/state is never revisited
            conn.execute("UPDATE maximo SET Seguimiento='CLOSE' WHERE OT='4'")
            conn.commit()
        db.init_db()
        self.assertEqual(self.rows()['4'], [None, None])

    def test_reconciliation_migration_preserves_v1_observations_and_can_run_twice(self):
        with closing(sqlite3.connect(':memory:')) as conn:
            conn.execute('CREATE TABLE client_migrations(name TEXT PRIMARY KEY)')
            conn.execute("INSERT INTO client_migrations VALUES ('inactive_reconciliation_v1')")
            conn.execute('CREATE TABLE maximo(OT TEXT, Ultima_comprobacion_estado TEXT)')
            conn.execute("INSERT INTO maximo VALUES ('1', '2025-01-01')")
            db._migrate_reconciliation_status(conn)
            db._migrate_reconciliation_status(conn)
            self.assertEqual(conn.execute("SELECT * FROM maximo").fetchall(), [('1', '2025-01-01', None)])

    def test_failed_attempt_does_not_replace_observation_and_moves_to_back_of_queue(self):
        with closing(db.get_connection()) as conn, conn:
            conn.executemany("INSERT INTO maximo (OT, Seguimiento, Activo) VALUES (?, 'APPR', ?)",
                             [('1', 0), ('2', None), ('3', 1), ('4', None)])
            conn.execute("UPDATE maximo SET Ultima_comprobacion_estado='2025-01-01' WHERE OT='1'")
        self.assertFalse(db.apply_reconciled_status('1', '  '))
        db.mark_reconciliation_attempt('2')
        db.mark_reconciliation_attempt('3')
        self.assertEqual(db.inactive_tracking_candidates(), [('4', 'APPR')])
        with closing(db.get_connection()) as conn, conn:
            self.assertEqual(conn.execute("SELECT Ultima_comprobacion_estado FROM maximo WHERE OT='1'").fetchone(),
                             ('2025-01-01',))
            # An attempt never touches Activo, whatever the row (MD-INFO-02: any row can be read).
            self.assertEqual(conn.execute("SELECT Activo, Ultima_comprobacion_estado FROM maximo WHERE OT='3'").fetchone(), (1, None))
            self.assertIsNotNone(conn.execute("SELECT Ultimo_intento_estado FROM maximo WHERE OT='3'").fetchone()[0])
            conn.execute("UPDATE maximo SET Ultimo_intento_estado=? WHERE OT='1'",
                         ((datetime.now() - timedelta(hours=25)).isoformat(),))
        self.assertEqual(db.inactive_tracking_candidates(), [('4', 'APPR'), ('1', 'APPR')])
        # Attempts are not observations and cannot veto a newer shared status.
        incoming = record('2', 'CAN')
        incoming['fields']['Seguimiento']['observed_at'] = '2025-03-01T10:00:00Z'
        with closing(db.get_connection()) as conn:
            import_catalogue(conn, {'generation': 'test', 'records': [incoming]})
            self.assertEqual(conn.execute("SELECT Seguimiento FROM maximo WHERE OT='2'").fetchone()[0], 'CAN')

    def test_direct_batch_of_five_failures_leaves_next_orders_eligible(self):
        import updater
        with closing(db.get_connection()) as conn:
            import_catalogue(conn, {'generation': 'test', 'records': [record(ot, 'APPR') for ot in '1234567']})
        with patch('shared_cache.enabled', return_value=False), patch.object(updater, 'open_information_record'), \
             patch.object(updater, 'create_edge_profile'), \
             patch.object(updater, 'setup_driver'), patch.object(updater, 'login'), \
             patch.object(updater, 'open_workorders_app'), patch.object(updater, 'cleanup_edge_profile'), \
             patch.object(updater, 'read_workorder_status',
                          side_effect=[RuntimeError('missing')] * 4 + [' ', 'CLOSE', 'ISSUE']) as read:
            with self.assertLogs(level='WARNING'):
                self.assertEqual(updater.read_workorder_information(), 0)
            self.assertEqual(db.inactive_tracking_candidates(), [('2', 'APPR'), ('1', 'APPR')])   # most recent first
            self.assertEqual(updater.read_workorder_information(), 2)
            self.assertEqual([call.args[1] for call in read.call_args_list], list('7654321'))
        self.assertEqual(db.inactive_tracking_candidates(), [])
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM maximo WHERE Ultimo_intento_estado IS NOT NULL "
                                          "AND Ultima_comprobacion_estado IS NULL").fetchone()[0], 5)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM shared_history_state WHERE key GLOB 'reconcile:*'").fetchone()[0], 2)

    def test_warehouse_terminal_only_deactivates_unknown_presence_but_manual_read_resolves_any_row(self):
        with closing(db.get_connection()) as conn, conn:
            conn.executemany("INSERT INTO maximo (OT, Seguimiento, Activo) VALUES (?, 'APPR', ?)",
                             [('1', None), ('2', None), ('3', 1), ('4', None), ('5', 0), ('6', 0)])
        # Warehouse operations keep their narrow contract: they do not resolve presence by themselves.
        self.assertTrue(db.apply_warehouse_status('1', 'CLOSE'))
        self.assertTrue(db.apply_warehouse_status('4', 'ISSUE'))
        self.assertTrue(db.apply_warehouse_status('5', 'CAN'))
        self.assertEqual(self.rows(), {'1': [0, None], '2': [None, None], '3': [1, None],
                                       '4': [None, None], '5': [0, None], '6': [0, None]})
        # An explicit read of the form decides presence: CLOSE/CAN -> 0, anything else -> 1.
        self.assertTrue(db.apply_observed_status('2', ' can '))
        self.assertTrue(db.apply_observed_status('3', 'CLOSE'))
        self.assertTrue(db.apply_observed_status('4', 'ISSUE'))
        self.assertTrue(db.apply_observed_status('6', 'SAT EXT'))
        rows = self.rows()
        self.assertEqual({ot: rows[ot][0] for ot in rows}, {'1': 0, '2': 0, '3': 0, '4': 1, '5': 0, '6': 1})
        self.assertIsNotNone(rows['2'][1])
        self.assertIsNotNone(rows['3'][1])
        self.assertIsNone(rows['4'][1])
        self.assertIsNone(rows['6'][1])

    def test_only_pending_unknown_enters_reconciliation(self):
        with closing(db.get_connection()) as conn:
            import_catalogue(conn, {'generation': 'a' * 32, 'records': [
                record('1', 'CLOSE'), record('2', 'CAN'), record('3', 'DAR SALIDA')]})
        self.assertEqual(db.inactive_tracking_candidates(None, None), [('3', 'DAR SALIDA')])
        self.assertEqual(db.inactive_tracking_candidate_count(None), 1)
        self.assertTrue(db.is_inactive_record('1'))
        self.assertFalse(db.is_inactive_record('3'))
        self.assertTrue(db.apply_reconciled_status('3', ' can '))
        rows = self.rows()
        self.assertEqual([rows[ot][0] for ot in '123'], [0, 0, 0])
        self.assertEqual(rows['1'][1:] + rows['2'][1:], [None, None])  # no read: grace falls back to Ultima_vez_visto
        self.assertIsNotNone(rows['3'][1])  # direct read: grace counted from the detection

    def test_all_pending_states_obey_window_and_active_guard(self):
        with closing(db.get_connection()) as conn, conn:
            conn.executemany("INSERT INTO maximo (OT,Seguimiento) VALUES (?,?)",
                             enumerate(db.INACTIVE_RECONCILIATION_TRACKING))
        self.assertEqual(len(db.inactive_tracking_candidates()), 5)
        self.assertEqual(db.inactive_tracking_candidate_count(), 6)
        self.assertTrue(db.apply_reconciled_status('0', 'INPRG'))
        self.assertTrue(db.apply_reconciled_status('1', 'CLOSE'))
        self.assertTrue(db.apply_reconciled_status('2', 'CAN'))
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Activo=1 WHERE OT='3'")
        # An active row is not in the queue, but a direct read of it is applied like any other.
        self.assertTrue(db.apply_reconciled_status('3', 'CLOSE'))
        self.assertEqual(db.inactive_tracking_candidates(), [('5', 'ISSUE'), ('4', 'DAR SALIDA')])
        self.assertEqual(self.rows()['0'][0], 1)
        self.assertEqual([self.rows()[ot][0] for ot in '123'], [0, 0, 0])


if __name__ == '__main__':
    unittest.main()
