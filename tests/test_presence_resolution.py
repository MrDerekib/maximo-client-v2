"""MD-INFO-02: every unknown OT is checked, and a direct read of the form decides Activo.

Synthetic data only. Activo means: the most recent authoritative observation between the
listing (presence/absence, Ultima_vez_visto) and a direct read of the OT form (Ultima_comprobacion_estado).
"""
import tests
import json
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import Mock, patch
import pandas as pd
import db
from shared_history import import_catalogue, stamp
from tests.test_support import temporary_directory

LISTING_COLUMNS = ['OT', 'Descripción', 'Nº_de_serie', 'Fecha', 'Cliente', 'Tipo_de_trabajo', 'Seguimiento', 'Planta']


def listing(*ots, tracking='ISSUE'):
    return pd.DataFrame([[ot, 'Equipo', 'S' + ot, '2026-01-01', 'TMB', 'REP', tracking, 'LAB-BAD'] for ot in ots],
                        columns=LISTING_COLUMNS)


def hours(base, count):
    return (base + timedelta(hours=count)).isoformat(timespec='seconds')


BASE = datetime(2026, 3, 1, 8)


class PresenceTestCase(unittest.TestCase):
    def setUp(self):
        temp = temporary_directory()
        self.root = Path(temp.__enter__())
        self.addCleanup(temp.__exit__, None, None, None)
        self.path = self.root / 'local.db'
        for patcher in (patch.object(db, 'get_connection', side_effect=self.connect),
                        patch.object(db, 'BACKUP_DIR', self.root / 'backups')):
            patcher.start()
            self.addCleanup(patcher.stop)
        db.init_db()

    def connect(self):
        # A throw-away database: durability (an fsync per commit) is not what these tests check.
        conn = sqlite3.connect(self.path)
        conn.execute('PRAGMA synchronous=OFF')
        conn.execute('PRAGMA journal_mode=MEMORY')
        return conn

    def insert(self, ot, tracking, active=None, **columns):
        values = {'OT': ot, 'Seguimiento': tracking, 'Activo': active, 'Planta': 'LAB-BAD', 'Nº_de_serie': 'S' + ot,
                  **columns}
        with closing(db.get_connection()) as conn, conn:
            conn.execute(f"INSERT INTO maximo ({','.join(values)}) VALUES ({','.join('?' for _ in values)})",
                         list(values.values()))

    def row(self, ot, *columns):
        with closing(db.get_connection()) as conn:
            return conn.execute(f"SELECT {','.join(columns)} FROM maximo WHERE OT=?", (ot,)).fetchone()

    def active(self, ot):
        return self.row(ot, 'Activo')[0]

    def import_history(self, ot, tracking, observed='2026-01-10T10:00:00Z'):
        item = {'ot': ot, 'identity': {'serial': 'S' + ot, 'site': 'LAB-BAD'}, 'readings': {},
                'fields': {'Nº_de_serie': {'value': 'S' + ot}, 'Planta': {'value': 'LAB-BAD'},
                           'Seguimiento': {'value': tracking, 'observed_at': observed}, 'Cliente': {'value': 'TMB'}}}
        with closing(db.get_connection()) as conn:
            import_catalogue(conn, {'generation': 'g' * 32 + ot, 'records': [item]})


class QueueTests(PresenceTestCase):
    def test_every_unknown_ot_enters_the_queue_whatever_its_tracking(self):
        trackings = ['SAT EXT', 'SAT INT', 'RETENIDO', 'PDTE CONFIRMAR', 'EN TALLER', 'APPR', 'INPRG',
                     'DAR SALIDA', 'ISSUE', None, '', 'ALGO NUEVO']
        for index, tracking in enumerate(trackings):
            self.insert(str(100 + index), tracking)
        self.insert('900', 'SAT EXT', active=0)   # absent from the listing in a state nobody asked to read
        self.insert('901', 'EN TALLER', active=1)  # listed and unverified: the listing is authoritative
        self.assertEqual(db.information_counts('status'), (len(trackings), 0))
        self.assertEqual(db.information_counts('full'), (len(trackings), 1))
        self.assertEqual(len(db.information_candidates('status', limit=None)), len(trackings))
        self.assertEqual(len(db.information_candidates('status', limit=5)), 5)
        self.assertEqual(db.information_counts('off'), (0, 0))

    def test_window_attempt_mark_and_priority(self):
        for ot in '1234':
            self.insert(ot, 'SAT EXT')
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Ultima_comprobacion_estado=? WHERE OT='2'", (hours(datetime.now(), -30),))
            conn.execute("UPDATE maximo SET Ultima_comprobacion_estado=? WHERE OT='3'", (hours(datetime.now(), -2),))
        db.mark_reconciliation_attempt('4')
        # Never checked first, then the oldest check. Recent checks and attempts wait for the 24 h window.
        self.assertEqual([item.ot for item in db.information_candidates('status', limit=None)], ['1', '2'])
        self.assertEqual([item.ot for item in db.information_candidates('status', limit=1)], ['1'])
        self.assertEqual(db.information_counts('status'), (2, 0))
        self.assertEqual([item.ot for item in db.information_candidates('status', limit=None, minimum_age_hours=None)],
                         ['1', '2', '3', '4'])
        self.assertEqual(self.active('4'), None)  # a failed attempt never decides presence

    def test_unknown_presence_goes_before_never_checked_inactive_rows(self):
        self.insert('1', 'APPR', active=0)
        self.insert('2', 'APPR', active=None)
        self.insert('3', 'APPR', active=0)
        # Unknown presence first; among the inactive ones the most recent OT first.
        self.assertEqual([item.ot for item in db.information_candidates('status')], ['2', '3', '1'])

    def test_pace_with_534_unknown_orders_and_a_batch_of_5(self):
        with closing(db.get_connection()) as conn, conn:
            conn.executemany(
                "INSERT INTO maximo (OT, Seguimiento, Activo, Planta, Nº_de_serie) VALUES (?, ?, NULL, 'LAB-BAD', ?)",
                [(str(1000 + number), ['SAT EXT', 'SAT INT', 'RETENIDO', 'EN TALLER'][number % 4], 'S' + str(1000 + number))
                 for number in range(534)])
        visited = []
        runs = 0
        while batch := db.information_candidates('status', limit=5):
            runs += 1
            for item in batch:  # a run reads at most `limit` orders; any outcome moves them behind the window
                visited.append(item.ot)
                db.apply_reconciled_status(item.ot, 'SAT EXT' if runs % 2 else 'CLOSE')
        self.assertEqual(runs, 107)  # ceil(534 / 5): about 18 h at 10-minute intervals
        self.assertEqual(len(visited), 534)
        self.assertEqual(len(set(visited)), 534)  # at most one visit per order inside the window
        self.assertEqual(db.information_counts('status'), (0, 0))
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM maximo WHERE Activo IS NULL').fetchone()[0], 0)

    def test_rows_verified_outside_the_listing_are_rechecked_after_the_window(self):
        self.insert('1', 'SAT EXT')
        db.apply_reconciled_status('1', 'SAT EXT', hours(datetime.now(), -30))
        self.assertEqual(self.active('1'), 1)
        self.assertEqual([item.ot for item in db.information_candidates('status')], ['1'])
        db.apply_reconciled_status('1', 'SAT EXT')  # fresh check
        self.assertEqual(db.information_candidates('status'), [])
        # A row simply listed is never a candidate: the listing already says it is active.
        self.insert('2', 'APPR', active=1, Ultima_vez_visto=hours(datetime.now(), -48))
        self.assertEqual(db.information_candidates('status'), [])

    def test_closed_rows_leave_the_queue(self):
        self.insert('1', 'SAT EXT')
        self.assertTrue(db.apply_reconciled_status('1', 'CLOSE', hours(datetime.now(), -48)))
        self.assertEqual(db.information_candidates('status'), [])


class ResolutionTests(PresenceTestCase):
    def test_close_and_can_deactivate_with_the_real_change_date_from_any_presence(self):
        changed = stamp(datetime.now() - timedelta(hours=3))
        for ot, active in (('1', None), ('2', 0), ('3', 1), ('4', None)):
            self.insert(ot, 'SAT EXT', active=active)
        for ot, status in (('1', 'CLOSE'), ('2', 'CAN'), ('3', ' close '), ('4', 'Can')):
            self.assertTrue(db.apply_reconciled_status(ot, status, changed_at=changed))
        for ot in '1234':
            active, since, date = self.row(ot, 'Activo', 'Inactivo_desde', 'Fecha_cambio_estado')
            self.assertEqual(active, 0)
            self.assertEqual(datetime.fromisoformat(since), datetime.fromisoformat(changed))
            self.assertIsNotNone(date)

    def test_grace_counts_from_the_real_change_not_from_detection(self):
        self.insert('1', 'SAT EXT')
        db.apply_reconciled_status('1', 'CLOSE', changed_at=stamp(datetime.now() - timedelta(hours=3)))
        self.insert('2', 'SAT EXT')
        db.apply_reconciled_status('2', 'CLOSE')  # no date: detection (now)
        shown = lambda grace: {row[0] for row in db.fetch_data('', 'OT', 'Todos', inactive_hours=grace)}
        self.assertEqual(shown(None), {'1', '2'})
        self.assertEqual(shown(2), {'2'})
        self.assertEqual(shown(4), {'1', '2'})
        self.assertEqual(shown(0), set())

    def test_missing_change_date_falls_back_to_the_detection_time(self):
        self.insert('1', 'SAT EXT')
        detected = datetime.now().replace(microsecond=0) - timedelta(minutes=5)
        db.apply_reconciled_status('1', 'CLOSE', detected.isoformat())
        since = db.get_connection().execute("SELECT Inactivo_desde FROM maximo").fetchone()[0]
        self.assertEqual(datetime.fromisoformat(since), detected.astimezone())

    def test_invalid_or_future_change_dates_are_ignored(self):
        self.insert('1', 'SAT EXT')
        db.apply_reconciled_status('1', 'CLOSE', changed_at=stamp(datetime.now() + timedelta(days=3)))
        self.assertEqual(self.active('1'), 0)
        since, date = self.row('1', 'Inactivo_desde', 'Fecha_cambio_estado')
        self.assertIsNone(date)
        self.assertLess(datetime.fromisoformat(since).timestamp(), datetime.now().timestamp() + 5)

    def test_other_states_activate_even_outside_the_listing_and_clear_the_grace(self):
        for ot, active in (('1', None), ('2', 0), ('3', 1)):
            self.insert(ot, 'APPR', active=active, Inactivo_desde='2026-01-01T10:00:00+00:00' if active == 0 else None)
            self.assertTrue(db.apply_reconciled_status(ot, 'SAT EXT'))
            self.assertEqual(self.row(ot, 'Activo', 'Inactivo_desde', 'Seguimiento', 'Ultima_vez_visto'),
                             (1, None, 'SAT EXT', None))  # Ultima_vez_visto keeps meaning "listed"
        self.assertEqual(db.information_counts('status')[0], 0)

    def test_reopening_a_closed_ot_makes_it_active_again(self):
        self.insert('1', 'CLOSE', active=0, Inactivo_desde='2026-01-01T10:00:00+00:00')
        self.assertTrue(db.apply_reconciled_status('1', 'INPRG'))
        self.assertEqual(self.row('1', 'Activo', 'Inactivo_desde'), (1, None))

    def test_rereading_a_closed_ot_never_restarts_its_grace(self):
        self.insert('1', 'SAT EXT')
        first = datetime.now() - timedelta(hours=5)
        db.apply_reconciled_status('1', 'CLOSE', first.isoformat())
        since = self.row('1', 'Inactivo_desde')[0]
        db.apply_reconciled_status('1', 'CLOSE', datetime.now().isoformat())
        db.apply_observed_status('1', 'CLOSE', datetime.now().isoformat())
        self.assertEqual(self.row('1', 'Inactivo_desde')[0], since)
        # Already hidden by absence: a late read does not make the OT visible again.
        self.insert('2', 'APPR', active=0, Inactivo_desde='2026-01-01T10:00:00+01:00')
        db.apply_reconciled_status('2', 'CAN')
        self.assertEqual(self.row('2', 'Activo', 'Inactivo_desde'), (0, '2026-01-01T10:00:00+01:00'))
        # A migrated row has no start at all and keeps falling back to its last sighting.
        self.insert('3', 'CLOSE', active=0, Ultima_vez_visto='2026-01-02T10:00:00')
        db.apply_observed_status('3', 'CLOSE')
        self.assertEqual(self.row('3', 'Activo', 'Inactivo_desde'), (0, None))

    def test_read_without_status_changes_nothing_but_the_attempt(self):
        for ot, active in (('1', None), ('2', 0), ('3', 1)):
            self.insert(ot, 'APPR', active=active)
            self.assertFalse(db.apply_reconciled_status(ot, '  '))
            self.assertFalse(db.apply_observed_status(ot, None))
            self.assertEqual(self.row(ot, 'Activo', 'Seguimiento', 'Ultima_comprobacion_estado'), (active, 'APPR', None))
            self.assertIsNotNone(self.row(ot, 'Ultimo_intento_estado')[0])

    def test_failed_visit_marks_the_attempt_for_any_presence_in_manual_and_automatic_reads(self):
        import updater
        for ot, active in (('1', None), ('2', 0), ('3', 1)):
            self.insert(ot, 'APPR', active=active)
        with patch('shared_cache.enabled', return_value=False), patch.object(updater, 'open_information_record'), \
             patch.object(updater, '_new_background_browser', return_value=(Mock(), None)), \
             patch.object(updater, 'open_workorders_app'), \
             patch.object(updater, 'read_workorder_status', side_effect=RuntimeError('boom')), \
             patch.object(updater, 'read_workorder_fault_description', return_value='Fallo'), \
             patch.object(updater, 'read_workorder_detailed_description', return_value=('Texto', 'Texto')), \
             self.assertLogs(level='WARNING'):
            updater.read_workorder_information('status', force_ots=['1', '2', '3'])
        for ot, active in (('1', None), ('2', 0), ('3', 1)):
            self.assertEqual(self.row(ot, 'Activo', 'Seguimiento', 'Ultima_comprobacion_estado'), (active, 'APPR', None))
            self.assertIsNotNone(self.row(ot, 'Ultimo_intento_estado')[0])

    def test_an_older_read_never_overwrites_a_newer_observation(self):
        self.insert('1', 'APPR')
        self.assertTrue(db.apply_reconciled_status('1', 'CLOSE', hours(BASE, 5)))
        self.assertFalse(db.apply_reconciled_status('1', 'ISSUE', hours(BASE, 1)))
        self.assertEqual(self.row('1', 'Seguimiento', 'Activo'), ('CLOSE', 0))
        # The listing is authoritative too: a read taken before the latest listing is stale for it.
        self.insert('2', 'APPR', active=1, Ultima_vez_visto=hours(BASE, 9))
        self.assertFalse(db.apply_reconciled_status('2', 'CLOSE', hours(BASE, 3)))
        self.assertEqual(self.row('2', 'Seguimiento', 'Activo'), ('APPR', 1))

    def test_unstamped_manual_read_never_fails_because_of_a_newer_stored_check(self):
        self.insert('1', 'SAT EXT')
        future = datetime.now() + timedelta(minutes=10)  # clock skew with a shared timestamp
        db.apply_reconciled_status('1', 'SAT EXT', future.isoformat())
        self.assertTrue(db.apply_observed_status('1', 'CLOSE'))  # what archive_external_close needs
        self.assertEqual(self.row('1', 'Seguimiento', 'Activo'), ('CLOSE', 0))
        # An explicitly stamped older read is simply stale: no error, nothing changes.
        self.assertFalse(db.apply_observed_status('1', 'ISSUE', hours(datetime.now(), -5)))
        self.assertEqual(self.row('1', 'Seguimiento', 'Activo'), ('CLOSE', 0))

    def test_status_read_leaves_ultima_vez_visto_and_publishes_in_the_usual_format(self):
        from shared_history import queue_reconciliation  # noqa: F401  (import check only)
        self.insert('5', 'SAT EXT', Fecha='2026-01-01', Ultima_vez_visto=None)
        db.apply_reconciled_status('5', 'ISSUE', hours(BASE, 2), changed_at=stamp(BASE))
        self.assertIsNone(self.row('5', 'Ultima_vez_visto')[0])
        with closing(db.get_connection()) as conn:
            events = conn.execute("SELECT value FROM shared_history_state WHERE key GLOB 'reconcile:*'").fetchall()
        self.assertEqual(len(events), 1)
        event = json.loads(events[0][0])
        self.assertEqual({k: event[k] for k in ('ot', 'status', 'serial')}, {'ot': '5', 'status': 'ISSUE', 'serial': 'S5'})
        self.assertEqual(event['observed_at'], stamp(hours(BASE, 2)))

    def test_contribution_keeps_the_old_client_format(self):
        from shared_cache import SharedCache
        from shared_history import contribution_root, flush_reconciliations
        folder = self.root / 'share'
        folder.mkdir()
        cache = SharedCache(folder, self.root / 'client')
        self.insert('7', 'SAT EXT', Fecha='2026-01-01', Cliente='TMB')
        changed = datetime.now() - timedelta(hours=2)
        db.apply_reconciled_status('7', 'CLOSE', datetime.now().isoformat(), changed_at=stamp(changed),
                                   contribution_root=contribution_root(cache))
        flush_reconciliations(cache)
        record = json.loads((folder / 'catalogo' / 'aportes' / '7.json').read_text(encoding='utf-8'))
        status = record['fields']['Seguimiento']
        self.assertEqual(set(status), {'value', 'observed_at', 'source', 'changed_at'})
        self.assertEqual(status['value'], 'CLOSE')
        self.assertEqual(datetime.fromisoformat(status['changed_at']).replace(microsecond=0).timestamp(),
                         changed.replace(microsecond=0).timestamp())


class InvariantTests(PresenceTestCase):
    """Cycles of listing + reconciliation over a status that does not change."""

    def cycles(self, ot, status, *, count=5, present=False, start=None, offset=0):
        """Returns Activo after each listing and after each reconciliation."""
        history = []
        for index in range(count):
            moment = BASE + timedelta(days=offset + index)
            frame = listing(ot, tracking='ISSUE') if present else listing('999')
            db.update_database_from_df(frame, shared_observation=hours(moment, 0))
            after_listing = self.active(ot)
            db.apply_reconciled_status(ot, status, hours(moment, 1), changed_at=start)
            history.append((after_listing, self.active(ot)))
        return history

    def test_a_status_that_does_not_change_does_not_alternate_when_absent_from_the_listing(self):
        for offset, (ot, source) in zip((0, 10, 20), (('1', 'listed'), ('2', 'history'), ('3', 'legacy'))):
            if source == 'listed':
                self.insert(ot, 'ISSUE', active=1, Ultima_vez_visto=hours(BASE, -48))
            elif source == 'history':
                self.import_history(ot, 'SAT EXT')
            else:
                self.insert(ot, 'SAT EXT')  # never in the shared history: absent + never verified
            history = self.cycles(ot, 'SAT EXT', offset=offset)
            with self.subTest(source=source):
                # Whatever happens on the first pass, no later cycle may flip Activo.
                self.assertEqual({after_listing for after_listing, _ in history[1:]}, {1})
                self.assertEqual({after_read for _, after_read in history}, {1})

    def test_closed_ot_stays_inactive_with_a_constant_start_over_the_cycles(self):
        self.insert('1', 'ISSUE', active=1, Ultima_vez_visto=hours(BASE, -48))
        start = stamp(BASE - timedelta(hours=1))
        history = self.cycles('1', 'CLOSE', start=start)
        self.assertEqual({value for pair in history[1:] for value in pair}, {0})
        self.assertEqual(datetime.fromisoformat(self.row('1', 'Inactivo_desde')[0]), datetime.fromisoformat(start))

    def test_listed_ot_never_alternates(self):
        self.insert('1', 'ISSUE', active=1, Ultima_vez_visto=hours(BASE, -48))
        history = self.cycles('1', 'ISSUE', present=True)
        self.assertEqual({value for pair in history for value in pair}, {1})

    def test_absence_does_not_revert_a_more_recent_direct_check(self):
        self.insert('1', 'ISSUE', active=1, Ultima_vez_visto=hours(BASE, 0))
        db.apply_reconciled_status('1', 'SAT EXT', hours(BASE, 2))
        db.update_database_from_df(listing('999'), shared_observation=hours(BASE, 3))  # listing after the check
        self.assertEqual(self.row('1', 'Activo', 'Seguimiento'), (1, 'SAT EXT'))
        # A listing observed before the check is older still.
        db.update_database_from_df(listing('999'), shared_observation=hours(BASE, 4))
        self.assertEqual(self.active('1'), 1)

    def test_leaving_the_listing_after_being_listed_still_deactivates(self):
        self.insert('1', 'ISSUE', active=1, Ultima_vez_visto=hours(BASE, 0))
        db.apply_reconciled_status('1', 'ISSUE', hours(BASE, 1))
        db.update_database_from_df(listing('1'), shared_observation=hours(BASE, 2))  # seen after the check
        self.assertEqual(self.active('1'), 1)
        db.update_database_from_df(listing('999'), shared_observation=hours(BASE, 3))  # then it left the listing
        self.assertEqual(self.row('1', 'Activo', 'Inactivo_desde')[0], 0)
        self.assertIsNotNone(self.row('1', 'Inactivo_desde')[0])

    def test_closed_status_in_a_row_with_activo_one_is_deactivated_by_absence(self):
        # The listing drops CLOSE/CAN at once: a closure known locally always ends the presence.
        self.insert('1', 'ISSUE', active=1, Ultima_vez_visto=hours(BASE, 0))
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Seguimiento='CLOSE', Ultima_comprobacion_estado=? WHERE OT='1'", (hours(BASE, 1),))
        db.update_database_from_df(listing('999'), shared_observation=hours(BASE, 2))
        self.assertEqual(self.active('1'), 0)

    def test_stale_listing_cannot_resurrect_a_closure_verified_after_it(self):
        self.insert('1', 'ISSUE', active=1, Ultima_vez_visto=hours(BASE, 0))
        db.apply_reconciled_status('1', 'CLOSE', hours(BASE, 5), changed_at=stamp(BASE + timedelta(hours=4)))
        since = self.row('1', 'Inactivo_desde')[0]
        # A shared listing observed before the closure still contains the OT.
        db.update_database_from_df(listing('1', tracking='ISSUE'), shared_observation=hours(BASE, 3))
        self.assertEqual(self.row('1', 'Activo', 'Seguimiento', 'Inactivo_desde'), (0, 'CLOSE', since))
        # The fresh listing is authoritative again.
        db.update_database_from_df(listing('1', tracking='ISSUE'), shared_observation=hours(BASE, 9))
        self.assertEqual(self.row('1', 'Activo', 'Seguimiento', 'Inactivo_desde'), (1, 'ISSUE', None))

    def test_absence_never_resurrects_and_leaves_inactive_rows_untouched(self):
        self.insert('1', 'ISSUE', active=1, Ultima_vez_visto=hours(BASE, 0))
        db.apply_reconciled_status('1', 'CAN', hours(BASE, 1))
        since = self.row('1', 'Inactivo_desde')[0]
        for step in range(2, 5):
            db.update_database_from_df(listing('999'), shared_observation=hours(BASE, step))
            self.assertEqual(self.row('1', 'Activo', 'Inactivo_desde'), (0, since))

    def test_presence_sets_activo_and_clears_the_history_marker(self):
        self.import_history('1', 'SAT EXT')
        self.import_history('2', 'EN TALLER')
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM shared_history_imports').fetchone()[0], 2)
        db.update_database_from_df(listing('1'), shared_observation=hours(BASE, 1))
        self.assertEqual((self.active('1'), self.active('2')), (1, None))
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute('SELECT ot FROM shared_history_imports').fetchall(), [('2',)])
        self.assertEqual(self.row('1', 'Ultima_vez_visto')[0], hours(BASE, 1))

    def test_absent_and_never_verified_keeps_the_current_behaviour(self):
        self.insert('1', 'EN TALLER', active=None)           # legacy unknown, not part of the shared history
        self.insert('2', 'EN TALLER', active=1)             # listed before, never verified
        self.import_history('3', 'EN TALLER')               # shared history stays unknown
        db.update_database_from_df(listing('999'), shared_observation=hours(BASE, 1))
        self.assertEqual((self.active('1'), self.active('2'), self.active('3')), (0, 0, None))
        for ot in '12':
            self.assertIsNotNone(self.row(ot, 'Inactivo_desde')[0])

    def test_closed_unknown_history_still_resolves_without_reading(self):
        self.import_history('1', 'CLOSE')
        self.assertEqual(self.row('1', 'Activo', 'Inactivo_desde'), (0, None))

    def test_shared_snapshot_never_changes_a_row_already_resolved_by_a_read(self):
        # Previous invariant, kept: only unknown rows adopt shared states.
        self.insert('1', 'SAT EXT', active=1)
        db.apply_reconciled_status('1', 'SAT EXT', hours(BASE, 1))
        self.import_history('1', 'CLOSE', observed=stamp(hours(BASE, 5)))
        self.assertEqual(self.row('1', 'Activo', 'Seguimiento'), (1, 'SAT EXT'))

    def test_null_row_with_a_non_terminal_check_is_classified_when_absent(self):
        # A NULL row never went through a read of the form, so it is "never verified": invariant (d).
        self.insert('1', 'SAT EXT', active=None, Ultima_comprobacion_estado=hours(BASE, -5))
        self.insert('2', 'CLOSE', active=None, Ultima_comprobacion_estado=hours(BASE, -5))
        db.update_database_from_df(listing('999'), shared_observation=hours(BASE, 1))
        self.assertEqual(self.row('1', 'Activo')[0], 0)
        self.assertIsNotNone(self.row('1', 'Inactivo_desde')[0])
        self.assertEqual(self.row('2', 'Activo')[0], 0)


class VisibleResultTests(PresenceTestCase):
    def test_result_sentences(self):
        started = datetime.now().replace(microsecond=0).isoformat()
        self.insert('1', 'SAT EXT')
        self.insert('2', 'SAT EXT')
        self.insert('3', 'APPR', active=1, Ultima_vez_visto='2026-02-01T10:00:00')
        self.insert('4', 'APPR')
        self.insert('5', 'APPR', active=1)
        with closing(db.get_connection()) as conn, conn:
            conn.execute("INSERT INTO shared_history_state VALUES ('last_listing', '2026-02-01T10:00:00')")
        changed = datetime(2026, 12, 2, 9, 30).astimezone()
        db.apply_observed_status('1', 'CLOSE', changed_at=stamp(changed.replace(tzinfo=None)))
        db.apply_observed_status('2', 'ISSUE')
        db.apply_observed_status('3', 'ISSUE')
        db.apply_observed_status('5', 'CAN')
        messages = db.status_read_results(['1', '2', '3', '4', '9'], started)
        self.assertEqual(messages[0], 'OT 1: CLOSE desde 02/12 09:30 → No activa')
        self.assertEqual(messages[1], 'OT 2: ISSUE → Activa en Maximo (fuera de tu listado)')
        self.assertEqual(messages[2], 'OT 3: ISSUE → Activa en Maximo')
        self.assertEqual(messages[3], 'OT 4: no se pudo comprobar el estado; se conserva APPR')
        self.assertEqual(messages[4], 'OT 9: no está en la base local')
        self.assertRegex(db.status_read_results(['5'], started)[0], r'^OT 5: CAN( desde .*)? → No activa$')

    def test_listing_records_which_observation_is_the_latest(self):
        db.update_database_from_df(listing('1'), shared_observation=hours(BASE, 1))
        with closing(db.get_connection()) as conn:
            self.assertEqual(conn.execute("SELECT value FROM shared_history_state WHERE key='last_listing'").fetchone()[0],
                             hours(BASE, 1))
        started = datetime.now().replace(microsecond=0).isoformat()
        db.apply_observed_status('1', 'ISSUE')
        self.assertEqual(db.status_read_results(['1'], started), ['OT 1: ISSUE → Activa en Maximo'])

    def test_fetch_data_can_return_the_last_check_after_the_other_columns(self):
        self.insert('1', 'SAT EXT', Descripción='Equipo')
        db.apply_observed_status('1', 'ISSUE', '2026-03-01T08:00:00')
        row = db.fetch_data('', 'OT', 'Todos', include_sync=True, include_fault=True, include_detail=True,
                            include_check=True)[0]
        self.assertEqual(row[-1], '2026-03-01T08:00:00')
        self.assertEqual(row[0], 1)  # Activo first, as before
        self.assertEqual(len(db.fetch_data('', 'OT', 'Todos', include_sync=True, include_fault=True, include_detail=True)[0]),
                         len(row) - 1)


class AutomaticReadTests(PresenceTestCase):
    def test_one_batch_reads_unknown_orders_resolves_them_and_keeps_everything_else_for_later(self):
        import updater
        trackings = ['SAT EXT', 'SAT INT', 'RETENIDO', 'APPR', 'EN TALLER', 'ISSUE', 'INPRG']
        for index, tracking in enumerate(trackings):
            self.insert(str(16 - index), tracking)   # the most recent OT (highest id) is read first
        answers = {'16': 'CLOSE', '15': 'SAT INT', '14': 'RETENIDO', '13': 'CAN', '12': 'EN TALLER'}
        with patch('shared_cache.enabled', return_value=False), patch.object(updater, 'open_information_record') as opened, \
             patch.object(updater, '_new_background_browser', return_value=(Mock(), None)), \
             patch.object(updater, 'open_workorders_app'), \
             patch.object(updater, 'read_status_change_time', return_value=stamp(datetime.now() - timedelta(hours=1))), \
             patch.object(updater, 'read_workorder_status', side_effect=lambda driver, ot, **kw: answers[ot]):
            self.assertEqual(updater.read_workorder_information('status', limit=5), 5)
            self.assertEqual([call.args[1] for call in opened.call_args_list], ['16', '15', '14', '13', '12'])
        self.assertEqual([self.active(ot) for ot in answers], [0, 1, 1, 0, 1])
        self.assertEqual(db.information_counts('status'), (2, 0))  # the other two wait for the next batch
        self.assertEqual({item.ot for item in db.information_candidates('status')}, {'11', '10'})

    def test_manual_refresh_resolves_a_row_that_never_appears_in_the_listing(self):
        import updater
        self.insert('1', 'EN TALLER', active=0, Inactivo_desde='2026-01-01T10:00:00+01:00')
        with patch('shared_cache.enabled', return_value=False), patch.object(updater, 'open_information_record'), \
             patch.object(updater, '_new_background_browser', return_value=(Mock(), None)), \
             patch.object(updater, 'open_workorders_app'), \
             patch.object(updater, 'read_status_change_time', return_value=None), \
             patch.object(updater, 'read_workorder_status', return_value='SAT EXT'), \
             patch.object(updater, 'read_workorder_fault_description', return_value='Fallo'), \
             patch.object(updater, 'read_workorder_detailed_description', return_value=('Texto', 'Texto')):
            self.assertEqual(updater.read_workorder_information('off', force_ots=['1']), 3)
        self.assertEqual(self.row('1', 'Activo', 'Seguimiento', 'Inactivo_desde', 'Ultima_vez_visto'),
                         (1, 'SAT EXT', None, None))
        self.assertEqual(db.get_fault_description('1'), 'Fallo')

    def test_descriptions_of_a_visit_are_saved_even_though_the_status_resolved_activo_first(self):
        import updater
        self.insert('1', 'SAT EXT')  # unknown: the full queue reads status + fault + detail in one visit
        with patch('shared_cache.enabled', return_value=False), patch.object(updater, 'open_information_record'), \
             patch.object(updater, '_new_background_browser', return_value=(Mock(), None)), \
             patch.object(updater, 'open_workorders_app'), patch.object(updater, 'read_status_change_time', return_value=None), \
             patch.object(updater, 'read_workorder_status', return_value='SAT EXT'), \
             patch.object(updater, 'read_workorder_fault_description', return_value='Fallo'), \
             patch.object(updater, 'read_workorder_detailed_description', return_value=('Texto', '<p>Texto</p>')):
            self.assertEqual(updater.read_workorder_information('full', limit=5), 3)
        self.assertEqual(self.active('1'), 1)
        self.assertEqual(db.get_fault_description('1'), 'Fallo')
        self.assertEqual(db.get_detailed_description('1')[0], 'Texto')
        self.assertEqual(db.information_counts('full'), (0, 0))


class RecentFirstOrderTests(PresenceTestCase):
    """MD-INFO-04: inside each group of the queue the most recent OT goes first (numeric comparison)."""

    def order(self, preset='status', **kwargs):
        return [item.ot for item in db.information_candidates(preset, limit=None, **kwargs)]

    def test_same_attempt_highest_ot_first_in_the_status_group(self):
        for ot in ('5', '7', '6'):
            self.insert(ot, 'APPR', active=None)
        self.assertEqual(self.order(), ['7', '6', '5'])
        self.assertEqual([item.ot for item in db.information_candidates('status', limit=2)], ['7', '6'])

    def test_same_attempt_highest_ot_first_in_the_description_group(self):
        for ot in ('11', '13', '12'):
            self.insert(ot, 'APPR', active=1)
        self.assertEqual(self.order('full'), ['13', '12', '11'])
        self.assertEqual([item.fields for item in db.information_candidates('full')], [('fault', 'detail')] * 3)

    def test_ids_of_different_length_are_compared_as_numbers(self):
        for ot in ('999', '1000', '99', '10000', '100'):
            self.insert(ot, 'APPR', active=None)
        self.assertEqual(self.order(), ['10000', '1000', '999', '100', '99'])

    def test_non_numeric_ids_stay_deterministic_after_the_numeric_ones(self):
        for ot in ('20', 'B', 'A', '3'):
            self.insert(ot, 'APPR', active=None)
        self.assertEqual(self.order(), ['20', '3', 'B', 'A'])   # text ids compare as 0 and then by OT, descending

    def test_an_older_attempt_still_goes_before_a_more_recent_ot(self):
        for ot in '123':
            self.insert(ot, 'APPR', active=None)
        now = datetime.now()
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Ultimo_intento_estado=? WHERE OT='3'", (hours(now, -30),))
            conn.execute("UPDATE maximo SET Ultimo_intento_estado=? WHERE OT='2'", (hours(now, -40),))
        # Never attempted first (highest id first), then the oldest attempt, whatever the id.
        self.assertEqual(self.order(), ['1', '2', '3'])
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Ultimo_intento_estado=? WHERE OT='1'", (hours(now, -35),))
        self.assertEqual(self.order(), ['2', '1', '3'])
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Ultimo_intento_estado=? WHERE OT='3'", (hours(now, -60),))
        self.assertEqual(self.order(), ['3', '2', '1'])

    def test_unknown_presence_still_precedes_inactive_and_active_before_the_ot_order(self):
        self.insert('9', 'APPR', active=0)
        self.insert('2', 'APPR', active=None)
        self.insert('8', 'APPR', active=0)
        self.insert('1', 'APPR', active=None)
        self.assertEqual(self.order(), ['2', '1', '9', '8'])

    def test_descriptions_of_active_orders_stay_before_the_status_group(self):
        self.insert('900', 'APPR', active=None)    # status review, the highest id
        self.insert('800', 'APPR', active=0)
        self.insert('2', 'APPR', active=1)         # active: only descriptions are due
        self.insert('1', 'APPR', active=1)
        queue = db.information_candidates('full', limit=None)
        self.assertEqual([(item.ot, 'status' in item.fields) for item in queue],
                         [('2', False), ('1', False), ('900', True), ('800', True)])
        # The status preset does not read descriptions of active OT: only the status group remains.
        self.assertEqual([item.ot for item in db.information_candidates('status', limit=None)], ['900', '800'])


if __name__ == '__main__':
    unittest.main()
