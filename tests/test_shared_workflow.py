import tests
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd
import db
from shared_cache import utc_now
from shared_workflow import SCOPE, list_turn, publish_list, sync_states
from tests.test_support import temporary_directory


class SharedWorkflowTests(unittest.TestCase):
    def test_unavailable_share_downloads_directly_but_busy_share_does_not(self):
        from shared_cache import CacheUnavailable
        from updater import _listing_for_update
        listing = pd.DataFrame([['123', 'Equipo', 'SER', '', '', '', 'APPR', 'LAB-BAD']])
        with patch('shared_cache.enabled', return_value=True), \
             patch('shared_updater.open_cache', side_effect=CacheUnavailable('offline')), \
             patch('updater._download_listing', return_value=(listing, utc_now())) as download:
            actual, observed = _listing_for_update(True, None)
            self.assertIs(actual, listing)
            self.assertTrue(observed)
            download.assert_called_once_with(True, None)

        with patch('shared_cache.enabled', return_value=True), \
             patch('shared_updater.open_cache'), \
             patch('shared_workflow.list_turn', side_effect=RuntimeError('Otro cliente descargando')), \
             patch('updater._download_listing') as download:
            with self.assertRaisesRegex(RuntimeError, 'Otro cliente'):
                _listing_for_update(True, None)
            download.assert_not_called()

    def test_shared_list_is_available_during_a_maximo_pause(self):
        from login_guard import ConnectionHealth, MaximoAccessBlockedError
        from updater import _listing_for_update
        with temporary_directory() as folder:
            cache = SimpleNamespace(root=Path(folder))
            listing = pd.DataFrame([['123', 'Equipo', 'SER', '', '', '', 'APPR', 'LAB-BAD']])
            with list_turn(cache, lambda: None, lambda: None) as (target, _):
                publish_list(target, listing, utc_now())
            health = ConnectionHealth()
            health.failed(MaximoAccessBlockedError("Radware"))
            with patch('login_guard.connection_health', health), \
                 patch('shared_cache.enabled', return_value=True), \
                 patch('shared_updater.open_cache', return_value=cache), \
                 patch('updater._download_listing') as download:
                result, observed = _listing_for_update(True, None)
                self.assertEqual(result.values.tolist(), listing.values.tolist())
                self.assertTrue(observed)
                self.assertIsNotNone(health.snapshot())
                download.assert_not_called()

    def test_second_client_reuses_list_without_downloading(self):
        with temporary_directory() as folder:
            cache = SimpleNamespace(root=Path(folder))
            with list_turn(cache, lambda: None, lambda: None) as (target, snapshot):
                self.assertIsNone(snapshot)
                published = publish_list(target, pd.DataFrame([
                    ['123', 'Equipo', 'SER', '', '', '', 'APPR', 'LAB-BAD'],
                ]), utc_now())
            with list_turn(cache, lambda: None, lambda: None) as (_, snapshot):
                self.assertEqual(snapshot, published)

    def test_migrates_pending_mvp_state_events_with_or_without_configured_share(self):
        for configured in (False, True):
            with self.subTest(configured=configured), temporary_directory() as folder:
                root = Path(folder)
                file = root / 'legacy.db'
                event = {'schema': 1, 'scope': SCOPE, 'ot': '123',
                         'serial': 'SER', 'status': 'CLOSE', 'observed_at': utc_now()}
                encoded = json.dumps(event)
                with closing(sqlite3.connect(file)) as conn, conn:
                    conn.execute('CREATE TABLE shared_state_outbox (ot TEXT PRIMARY KEY, payload TEXT NOT NULL)')
                    conn.execute('INSERT INTO shared_state_outbox VALUES (?,?)', ('123', encoded))
                with patch.object(db, 'get_connection', side_effect=lambda: sqlite3.connect(file)), \
                     patch.object(db, 'BACKUP_DIR', root / 'backups'), \
                     patch('shared_cache.shared_root', return_value=str(root) if configured else None):
                    db.init_db()
                    db.init_db()
                    with closing(db.get_connection()) as conn:
                        self.assertEqual(conn.execute('SELECT * FROM shared_state_outbox').fetchall(),
                                         [(str(root).casefold() if configured else '', '123', encoded)])
                    with patch('shared_workflow.enabled', return_value=True):
                        sync_states(SimpleNamespace(root=root))
                    self.assertEqual(json.loads((root / 'cambios-estado/123.json').read_text(encoding='utf-8')), event)
                    with closing(db.get_connection()) as conn:
                        self.assertEqual(conn.execute('SELECT * FROM shared_state_outbox').fetchall(), [])

    def test_newer_operation_is_shared_and_survives_old_list(self):
        with temporary_directory() as folder:
            root = Path(folder)
            current = root / 'first.db'
            with patch.object(db, 'get_connection', side_effect=lambda: sqlite3.connect(current)), \
                 patch.object(db, 'BACKUP_DIR', root/'backups'), \
                 patch('shared_workflow.enabled', return_value=True), \
                 patch('shared_workflow.shared_root', return_value=str(root)), \
                 patch('shared_updater.open_cache', return_value=SimpleNamespace(root=root)):
                observed = (datetime.now() - timedelta(minutes=5)).isoformat(timespec='seconds')
                listing = pd.DataFrame([['123', 'Equipo', 'SER', '', '', '', 'APPR', 'LAB-BAD']])
                db.update_database_from_df(listing, shared_observation=observed)
                self.assertTrue(db.apply_warehouse_status('123', 'CLOSE'))
                sync_states()
                current = root / 'second.db'
                db.update_database_from_df(listing, shared_observation=observed)
                # Process-local tracking is separate on different clients.
                with patch('shared_workflow._seen_events', {}):
                    self.assertEqual(sync_states(), 1)
                newer_export = (datetime.now() - timedelta(minutes=4)).isoformat(timespec='seconds')
                db.update_database_from_df(listing, shared_observation=newer_export)
                with closing(db.get_connection()) as conn:
                    self.assertEqual(conn.execute("SELECT Seguimiento FROM maximo WHERE OT='123'").fetchone()[0], 'CLOSE')
