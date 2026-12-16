import tests
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import db
from shared_cache import CacheBusy, SharedCache, atomic_json, utc_now
from shared_history import sync_contributions
from shared_replica import SharedRoute
from tests.test_support import temporary_directory


class ReplicaTests(unittest.TestCase):
    def test_clients_agree_on_backup_and_failback_keeps_updates_in_both_directions(self):
        # The simulated outage must be seen at once, not after the availability probe expires.
        self.enterContext(patch("shared_replica.AVAILABILITY_SECONDS", 0))
        with temporary_directory() as folder:
            root = Path(folder)
            primary, backup = root / "primary", root / "backup"
            primary.mkdir()
            backup.mkdir()
            first, second = SharedRoute(primary, backup), SharedRoute(primary, backup)
            self.assertEqual(first.resolve(), primary)
            (primary / "cambios-estado").mkdir()
            state = {"serial": "S", "observed_at": utc_now(), "status": "APPR"}
            atomic_json(primary / "cambios-estado/123.json", state)
            first_activity, second_activity = [], []
            with patch("shared_replica.replicate", side_effect=OSError("interrumpida")):
                with self.assertRaises(OSError):
                    first.maintain(first_activity.append)
            self.assertEqual(first_activity, [True, False])
            first_activity.clear()

            def track_first(syncing):
                first_activity.append(syncing)
                if syncing:
                    with self.assertRaises(CacheBusy):
                        second.maintain(second_activity.append)

            first.maintain(track_first)
            second.maintain(second_activity.append)
            self.assertEqual(first_activity, [True, False])
            self.assertEqual(second_activity, [])
            self.assertTrue((backup / "cambios-estado/123.json").is_file())
            with patch("shared_replica._available", side_effect=lambda path: path == backup):
                self.assertEqual(first.resolve(), backup)
                self.assertEqual(second.resolve(), backup)
                with self.assertRaises(CacheBusy), first.write(primary):
                    self.fail("A stale writer must never publish to the old root")
                with second.write(backup):
                    newer = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
                    atomic_json(backup / "cambios-estado/123.json",
                                dict(state, status="CLOSE", observed_at=newer))
            # The primary may also have data that never reached the old backup.
            atomic_json(primary / "cambios-estado/456.json", state)
            with patch("shared_replica.RECOVERY_SECONDS", 0):
                second.maintain()
            self.assertEqual(first.resolve(), primary)
            self.assertIn("CLOSE", (primary / "cambios-estado/123.json").read_text(encoding="utf-8"))
            self.assertTrue((backup / "cambios-estado/456.json").is_file())

    def test_replica_merges_complementary_averia_fields(self):
        from shared_replica import replicate
        with temporary_directory() as folder:
            root = Path(folder)
            left, right = root / "left", root / "right"
            left.mkdir()
            right.mkdir()
            first = SharedCache(left, root / "client1")
            second = SharedCache(right, root / "client2")
            identity = {"serial": "S", "site": "LAB-BAD"}
            seen = utc_now()
            first.publish("averias", "123", identity, {
                "fault": {"checked": True, "text": "avería", "observed_at": seen}})
            second.publish("averias", "123", identity, {
                "detail": {"checked": True, "text": "detalle", "observed_at": seen}})
            replicate(right, left)
            self.assertEqual(set(first.read("averias", "123", identity)["fields"]), {"fault", "detail"})

    def test_unique_local_order_is_visible_to_a_second_database(self):
        with temporary_directory() as folder:
            root = Path(folder)
            share = root / "share"
            share.mkdir()
            first = SharedCache(share, root / "first")
            second = SharedCache(share, root / "second")
            current = root / "first.db"
            with patch.object(db, "get_connection", side_effect=lambda: sqlite3.connect(current)), \
                 patch.object(db, "BACKUP_DIR", root / "backups"), \
                 patch("config.load_config", side_effect=lambda: SimpleNamespace(db_path=str(current))):
                db.init_db()
                with closing(db.get_connection()) as conn, conn:
                    conn.execute("""INSERT INTO maximo (OT,Descripción,Nº_de_serie,Planta,Seguimiento)
                                    VALUES ('123','Equipo','S','LAB-BAD','APPR')""")
                sync_contributions(first)
                self.assertEqual(len(list((share / "catalogo/aportes").glob("*.json"))), 1)
                current = root / "second.db"
                db.init_db()
                self.assertEqual(sync_contributions(second)["inserted"], 1)
                self.assertEqual(sync_contributions(second)["inserted"], 0)
                with closing(db.get_connection()) as conn:
                    self.assertEqual(conn.execute("SELECT Activo FROM maximo WHERE OT='123'").fetchone(), (None,))
