"""MD-INFO-05: a closed OT read directly but never listed here is last seen when it closed.

Synthetic data only. Ultima_vez_visto is local wall time with seconds and no offset (like the
listing writes it); Fecha_cambio_estado is local without offset; Inactivo_desde keeps its offset.
"""
import tests
import re
from contextlib import closing
from datetime import datetime, timedelta
from unittest.mock import patch

import db
from shared_history import stamp
from tests.test_presence_resolution import PresenceTestCase, listing

SEEN_FORMAT = re.compile(r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$')


def hours_ago(count):
    return datetime.now() - timedelta(hours=count)


class FillOnReadTests(PresenceTestCase):
    def close(self, ot='1', status='CLOSE', ago=3, **kwargs):
        return db.apply_reconciled_status(ot, status, changed_at=stamp(hours_ago(ago)), **kwargs)

    def test_a_closed_ot_never_listed_gets_the_change_date(self):
        self.insert('1', 'APPR', active=None)
        self.assertTrue(self.close('1', 'CLOSE'))
        seen, changed, since = self.row('1', 'Ultima_vez_visto', 'Fecha_cambio_estado', 'Inactivo_desde')
        self.assertEqual(self.active('1'), 0)
        self.assertRegex(seen, SEEN_FORMAT)
        self.assertEqual(seen, datetime.fromisoformat(changed).isoformat(timespec='seconds'))
        self.assertIsNotNone(datetime.fromisoformat(since).tzinfo)   # the grace start keeps its offset

    def test_can_and_the_manual_path_fill_it_too(self):
        self.insert('1', 'APPR', active=None)
        self.insert('2', 'APPR', active=None)
        self.close('1', 'CAN')
        self.assertTrue(db.apply_observed_status('2', 'CLOSE', changed_at=stamp(hours_ago(5))))
        for ot in '12':
            self.assertRegex(self.row(ot, 'Ultima_vez_visto')[0], SEEN_FORMAT)

    def test_an_existing_value_is_never_overwritten(self):
        self.insert('1', 'APPR', active=1, Ultima_vez_visto='2026-01-05T08:00:00')
        self.close('1')
        self.assertEqual(self.row('1', 'Ultima_vez_visto')[0], '2026-01-05T08:00:00')
        self.assertEqual(self.active('1'), 0)

    def test_without_a_usable_change_date_nothing_is_filled(self):
        for ot in '123':
            self.insert(ot, 'APPR', active=None)
        db.apply_reconciled_status('1', 'CLOSE')                                              # no date
        db.apply_reconciled_status('2', 'CLOSE', changed_at=stamp(datetime.now() + timedelta(days=3)))   # future
        db.apply_reconciled_status('3', 'CLOSE', changed_at='no es una fecha')
        for ot in '123':
            self.assertEqual((self.active(ot), self.row(ot, 'Ultima_vez_visto')[0]), (0, None))

    def test_a_non_terminal_status_does_not_fill_it(self):
        self.insert('1', 'APPR', active=None)
        db.apply_reconciled_status('1', 'ISSUE', changed_at=stamp(hours_ago(3)))
        self.assertEqual((self.active('1'), self.row('1', 'Ultima_vez_visto')[0]), (1, None))

    def test_the_value_is_never_later_than_the_check(self):
        self.insert('1', 'APPR', active=None)
        checked = hours_ago(10).isoformat(timespec='seconds')
        db.apply_reconciled_status('1', 'CLOSE', checked, changed_at=stamp(hours_ago(2)))
        self.assertEqual(self.row('1', 'Ultima_vez_visto')[0], checked)

    def test_the_grace_still_counts_from_inactivo_desde(self):
        self.insert('1', 'APPR', active=None)
        self.close('1', ago=3)
        since = datetime.fromisoformat(self.row('1', 'Inactivo_desde')[0])
        self.assertAlmostEqual(db.next_inactive_expiry(24), since.timestamp() + 24 * 3600, delta=1)
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Ultima_vez_visto='2000-01-01T00:00:00'")   # far in the past: irrelevant
        self.assertAlmostEqual(db.next_inactive_expiry(24), since.timestamp() + 24 * 3600, delta=1)
        self.assertEqual([row[0] for row in db.fetch_data('', 'OT', None, inactive_hours=24)], ['1'])


class ListingInteractionTests(PresenceTestCase):
    def test_a_later_listing_decides_as_before(self):
        for ot in '12':
            self.insert(ot, 'APPR', active=None)
            db.apply_reconciled_status(ot, 'CLOSE', hours_ago(3).isoformat(), changed_at=stamp(hours_ago(4)))
        filled = self.row('1', 'Ultima_vez_visto')[0]
        self.assertRegex(filled, SEEN_FORMAT)
        # A listing without the OT neither reopens it nor touches the stored date.
        db.update_database_from_df(listing('9'))
        self.assertEqual((self.active('1'), self.row('1', 'Ultima_vez_visto')[0]), (0, filled))
        # A listing that has it and is newer than the check wins, exactly as before.
        db.update_database_from_df(listing('1'))
        self.assertEqual(self.active('1'), 1)
        self.assertNotEqual(self.row('1', 'Ultima_vez_visto')[0], filled)
        self.assertEqual((self.active('2'), self.row('2', 'Ultima_vez_visto')[0]), (0, filled))
        # Absence afterwards deactivates it with a fresh grace, not from the old date.
        db.update_database_from_df(listing('9'))
        self.assertEqual(self.active('1'), 0)
        before = self.row('1', 'Activo', 'Ultima_vez_visto', 'Inactivo_desde')
        db.update_database_from_df(listing('9'))   # nothing oscillates on a repeated listing
        self.assertEqual(self.row('1', 'Activo', 'Ultima_vez_visto', 'Inactivo_desde'), before)

    def test_a_stale_listing_does_not_reopen_the_closed_ot(self):
        self.insert('1', 'APPR', active=None)
        db.apply_reconciled_status('1', 'CLOSE', hours_ago(1).isoformat(), changed_at=stamp(hours_ago(2)))
        db.update_database_from_df(listing('1', tracking='CLOSE'), shared_observation=hours_ago(5).isoformat(timespec='seconds'))
        self.assertEqual(self.active('1'), 0)   # a check newer than the listing keeps the closure

    def test_a_reopened_ot_is_still_verified_outside_the_listing(self):
        self.insert('1', 'APPR', active=None)
        db.apply_reconciled_status('1', 'CLOSE', hours_ago(30).isoformat(), changed_at=stamp(hours_ago(31)))
        db.apply_reconciled_status('1', 'APPR', hours_ago(26).isoformat())   # reopened, newer than the stored date
        self.assertEqual(self.active('1'), 1)
        self.assertEqual([item.ot for item in db.information_candidates('status')], ['1'])
        db.update_database_from_df(listing('9'))   # absence does not deactivate what a read verified afterwards
        self.assertEqual(self.active('1'), 1)


class MigrationTests(PresenceTestCase):
    def rerun(self):
        with closing(db.get_connection()) as conn, conn:
            conn.execute("DELETE FROM client_migrations WHERE name='last_seen_from_change_v1'")
        db.init_db()

    def test_fills_only_closed_inactive_rows_without_a_value_and_runs_once(self):
        since = '2026-02-01T10:00:00+00:00'
        local = '2026-02-01T11:00:00.123456'
        self.insert('1', 'CLOSE', active=0, Inactivo_desde=since, Fecha_cambio_estado=local)
        self.insert('2', 'CAN', active=0, Inactivo_desde=since, Fecha_cambio_estado='2026-02-02T08:30:00')
        self.insert('3', 'CLOSE', active=0, Inactivo_desde=since, Fecha_cambio_estado=local, Ultima_vez_visto='2026-01-01T00:00:00')
        self.insert('4', 'CLOSE', active=0, Inactivo_desde=since)                                  # no change date
        self.insert('5', 'APPR', active=0, Inactivo_desde=since, Fecha_cambio_estado=local)        # not CLOSE/CAN
        self.insert('6', 'CLOSE', active=1, Fecha_cambio_estado=local)                             # active
        self.insert('7', 'CLOSE', active=None, Fecha_cambio_estado=local)                          # unknown presence
        self.insert('8', 'CLOSE', active=0, Fecha_cambio_estado=local)                             # grace not anchored: stays hidden
        self.insert('9', 'CLOSE', active=0, Inactivo_desde=since, Fecha_cambio_estado='basura')    # unreadable date
        self.rerun()
        seen = {ot: self.row(ot, 'Ultima_vez_visto')[0] for ot in '123456789'}
        self.assertEqual(seen, {'1': '2026-02-01T11:00:00', '2': '2026-02-02T08:30:00', '3': '2026-01-01T00:00:00',
                                '4': None, '5': None, '6': None, '7': None, '8': None, '9': None})
        for ot in '12':
            self.assertRegex(seen[ot], SEEN_FORMAT)
        self.assertEqual(self.row('1', 'Inactivo_desde', 'Fecha_cambio_estado', 'Activo'), (since, local, 0))
        # Idempotent: it is recorded and a second start touches nothing, not even a row that now qualifies.
        with closing(db.get_connection()) as conn, conn:
            conn.execute("UPDATE maximo SET Ultima_vez_visto=NULL WHERE OT='1'")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM client_migrations WHERE name='last_seen_from_change_v1'").fetchone()[0], 1)
        db.init_db()
        self.assertIsNone(self.row('1', 'Ultima_vez_visto')[0])

    def test_running_it_again_does_not_change_filled_rows(self):
        self.insert('1', 'CLOSE', active=0, Inactivo_desde='2026-02-01T10:00:00+00:00', Fecha_cambio_estado='2026-02-01T11:00:00')
        self.rerun()
        first = self.row('1', 'Ultima_vez_visto')[0]
        self.rerun()
        self.assertEqual(self.row('1', 'Ultima_vez_visto')[0], first)

    def test_the_migration_keeps_the_grace_and_the_queue_untouched(self):
        recent = hours_ago(2)
        self.insert('1', 'CLOSE', active=0, Inactivo_desde=recent.astimezone().isoformat(),
                    Fecha_cambio_estado=recent.isoformat())
        expiry = db.next_inactive_expiry(24)
        self.rerun()
        self.assertIsNotNone(self.row('1', 'Ultima_vez_visto')[0])
        self.assertEqual(db.next_inactive_expiry(24), expiry)
        self.assertEqual(db.information_candidates('status'), [])


if __name__ == '__main__':
    import unittest
    unittest.main()
