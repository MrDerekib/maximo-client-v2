import tests  # Isolate application data before importing product modules.
import sqlite3
import unittest
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import db
from search_filters import load_profiles, save_profiles, validate_filters
from tests.test_support import temporary_directory


class FilterTests(unittest.TestCase):
    def setUp(self):
        self.temp = temporary_directory()
        self.temp_path = self.temp.__enter__()
        self.addCleanup(self.temp.__exit__, None, None, None)
        self.path = Path(self.temp_path) / "data.db"
        self.backup_dir = Path(self.temp_path) / "backups"
        self.backup_patch = patch.object(db, "BACKUP_DIR", self.backup_dir)
        self.backup_patch.start()
        self.addCleanup(self.backup_patch.stop)
        self.connection_patch = patch.object(db, "get_connection", side_effect=lambda: sqlite3.connect(self.path))
        self.connection_patch.start()
        self.addCleanup(self.connection_patch.stop)
        db.init_db()
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executemany("""INSERT INTO maximo (
                OT, Descripción, Nº_de_serie, Fecha, Cliente, Tipo_de_trabajo, Seguimiento, Planta
            ) VALUES (?,?,?,?,?,?,?,?)""", [
                ("1", "Radio cabina", "001", "2026-01-01", "TMB", "REP", "EN TALLER", "LAB"),
                ("2", "Radio cabina", "002", "2026-02-01", "TMB", "REP", "RETENIDO", "LAB"),
                ("3", "Radio taller", "003", "2026-03-01", "OTRO", "GAR", "EN TALLER", "LAB"),
                ("4", "Display 100%", "004", None, "TMB", "GAR", None, "LAB"),
            ])
            conn.commit()

    def ids(self, advanced, client="Todos"):
        return [row[0] for row in db.fetch_data("", "OT", client, advanced)]

    def test_comma_search_returns_multiple_ots_without_duplicates(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executemany('INSERT INTO maximo (OT,Nº_de_serie,Cliente) VALUES (?,?,?)',[
                ('4428954','27890090298','TMB'),('4428920','ABC123','OTRO'),('4428818','ZZ99','TMB')])
            conn.commit()
        query='4428954, 4428920,, 4428818,4428954, '
        self.assertEqual({r[0] for r in db.fetch_data(query,'OT','Todos')}, {'4428954','4428920','4428818'})
        self.assertEqual({r[0] for r in db.fetch_data('2789 298, abc123','Nº_de_serie','Todos')}, {'4428954','4428920'})
        self.assertEqual([r[0] for r in db.fetch_data('2789 298, abc123','Nº_de_serie','TMB')], ['4428954'])

    def test_search_alternatives_respect_other_filters_and_empty_list_is_not_all(self):
        self.assertEqual({r[0] for r in db.fetch_data('Radio cabina, Display','Descripción','Todos')}, {'1','2','4'})
        self.assertEqual({r[0] for r in db.fetch_data('Radio cabina, Display','Descripción','Todos',{'tracking':['RETENIDO']})}, {'2'})
        self.assertEqual(db.fetch_data(' , , ','OT','Todos'), [])
        self.assertEqual(len(db.fetch_data('','OT','Todos')),4)
        self.assertEqual(db.fetch_data("x' OR 1=1 --, inexistente",'OT','Todos'), [])

    def test_warehouse_status_updates_only_the_verified_status_and_next_import_wins(self):
        import pandas as pd
        with closing(sqlite3.connect(self.path)) as conn:
            before=conn.execute('SELECT Activo,Ultima_vez_visto FROM maximo WHERE OT=?',('1',)).fetchone()
        self.assertTrue(db.apply_warehouse_status('1','SAT EXT','2026-11-06T12:00:00'))
        with closing(sqlite3.connect(self.path)) as conn:
            row=conn.execute('SELECT Seguimiento,Ultima_comprobacion_estado,Activo,Ultima_vez_visto FROM maximo WHERE OT=?',('1',)).fetchone()
        self.assertEqual(row[:2],('SAT EXT','2026-11-06T12:00:00'))
        self.assertEqual(row[2:],before)
        frame=pd.DataFrame([('1','Radio cabina','001','2026-01-01','TMB','REP','DAR SALIDA','LAB')])
        db.update_database_from_df(frame)
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute('SELECT Seguimiento FROM maximo WHERE OT=?',('1',)).fetchone()[0],'DAR SALIDA')
        self.assertFalse(db.apply_warehouse_status('999','CLOSE'))

    def test_client_and_tracking(self):
        self.assertEqual(self.ids({"tracking": ["EN TALLER"]}, "TMB"), ["1"])

    def test_import_normalizes_categories_and_repeat_has_no_changes(self):
        import pandas as pd
        frame = pd.DataFrame([("5", "Radio\u00a0cabina", "A\u00a0B", "2026-01-01",
                               " TMB\u00a0 SUR ", " REP  TALLER ", "DAR\u00a0SALIDA", "LAB")])
        self.assertEqual(db.update_database_from_df(frame), (1, 0))
        self.assertEqual(db.update_database_from_df(frame), (0, 0))
        with closing(sqlite3.connect(self.path)) as conn:
            row = conn.execute("SELECT * FROM maximo WHERE OT='5'").fetchone()
        self.assertEqual(row[1:3], ("Radio\u00a0cabina", "A\u00a0B"))
        self.assertEqual(row[4:7], ("TMB SUR", "REP TALLER", "DAR SALIDA"))
        frame.iloc[0, 6] = " EN\u00a0TALLER  "
        self.assertEqual(db.update_database_from_df(frame), (0, 1))
        self.assertEqual(self.ids({"tracking": ["EN TALLER"]}), ["1", "3", "5"])
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT Seguimiento FROM maximo WHERE OT='5'").fetchone()[0], "EN TALLER")

    def test_successful_import_marks_missing_rows_inactive_and_reactivates_them(self):
        import pandas as pd
        frame = pd.DataFrame([("1", "Radio cabina", "001", "2026-01-01", "TMB", "REP", "EN TALLER", "LAB")])
        db.update_database_from_df(frame)
        with closing(sqlite3.connect(self.path)) as conn:
            states = dict(conn.execute("SELECT OT, Activo FROM maximo"))
            last_seen = conn.execute("SELECT Ultima_vez_visto FROM maximo WHERE OT='1'").fetchone()[0]
        self.assertEqual(states["1"], 1)
        self.assertEqual(states["2"], 0)
        self.assertTrue(last_seen)
        self.assertEqual(db.fetch_data("2", "OT", "Todos", inactive_hours=0), [])

        restored = pd.DataFrame([("2", "Radio cabina", "002", "2026-02-01", "TMB", "REP", "RETENIDO", "LAB")])
        db.update_database_from_df(restored)
        self.assertEqual(db.fetch_data("2", "OT", "Todos", inactive_hours=0)[0][0], "2")
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT Activo FROM maximo WHERE OT='2'").fetchone()[0], 1)

    def test_inactive_visibility_defaults_validation_and_roundtrip(self):
        from config import AppConfig, MAX_INACTIVE_GRACE_HOURS, _config_data
        self.assertIsNone(AppConfig().inactive_hours)
        self.assertIsNone(AppConfig(inactive_visibility=[]).inactive_hours)
        self.assertEqual(AppConfig(inactive_visibility="hide").inactive_hours, 0)
        for invalid in (None, True, 0, "x", -1, MAX_INACTIVE_GRACE_HOURS + 1):
            self.assertEqual(AppConfig(inactive_visibility="grace", inactive_grace_hours=invalid).inactive_hours, 24)
        cfg = AppConfig(inactive_visibility="grace", inactive_grace_hours=72)
        self.assertEqual(AppConfig(**_config_data(cfg)).inactive_hours, 72)

    def test_late_detection_starts_grace_only_once_until_reappearance(self):
        import pandas as pd
        present = pd.DataFrame([("1", "Radio cabina", "001", "2026-01-01", "TMB", "REP", "EN TALLER", "LAB")])
        absent = pd.DataFrame([("2", "Radio cabina", "002", "2026-02-01", "TMB", "REP", "RETENIDO", "LAB")])
        def state():
            with closing(sqlite3.connect(self.path)) as conn:
                return conn.execute("SELECT Activo, Ultima_vez_visto, Inactivo_desde FROM maximo WHERE OT='1'").fetchone()

        last_seen = "2026-01-01T10:00:00"
        db.update_database_from_df(present, shared_observation=last_seen)
        detected = datetime(2026, 1, 15, 10)
        with patch.object(db, "datetime", wraps=datetime) as clock:
            clock.now.return_value = detected
            db.update_database_from_df(absent, shared_observation="2026-01-14T20:00:00")
            first = state()
            self.assertEqual(first, (0, last_seen, detected.astimezone().isoformat()))
            db.update_database_from_df(present, shared_observation="2026-01-14T19:00:00")
            self.assertEqual(state(), first)
            clock.now.return_value = detected.replace(hour=11)
            db.update_database_from_df(absent)
            self.assertEqual(state(), first)
            with patch("time.time", return_value=detected.timestamp() + 7200) as now:
                self.assertEqual(db.next_inactive_expiry(2), now.return_value)
                self.assertEqual(db.fetch_data("1", "OT", "Todos", inactive_hours=2)[0][0], "1")
                self.assertEqual(db.fetch_data("1", "OT", "Todos", inactive_hours=0), [])
                now.return_value += .001
                self.assertEqual(db.fetch_data("1", "OT", "Todos", inactive_hours=2), [])
            clock.now.return_value = detected.replace(day=16)
            db.update_database_from_df(present)
            self.assertEqual(state(), (1, "2026-01-16T10:00:00", None))
            # Even a second import within the same second must detect a fresh absence.
            db.update_database_from_df(absent)
            self.assertEqual(state(), (0, "2026-01-16T10:00:00", clock.now.return_value.astimezone().isoformat()))

    def test_failed_import_rolls_back_reactivation_and_absence(self):
        import pandas as pd
        listing = pd.DataFrame([("1", "Radio cabina", "001", "2026-01-01", "TMB", "REP", "EN TALLER", "LAB")])
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("UPDATE maximo SET Activo=0, Inactivo_desde='2026-01-15T10:00:00' WHERE OT='1'")
            conn.execute("UPDATE maximo SET Activo=1 WHERE OT='2'")
            conn.execute("""CREATE TRIGGER reject_absence BEFORE UPDATE OF Activo ON maximo
                            WHEN NEW.Activo=0 BEGIN SELECT RAISE(ABORT, 'test'); END""")
            conn.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            db.update_database_from_df(listing)
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT Activo, Inactivo_desde FROM maximo WHERE OT IN ('1','2') ORDER BY OT").fetchall(),
                             [(0, "2026-01-15T10:00:00"), (1, None)])

    def test_existing_inactive_rows_keep_last_seen_after_additive_migration(self):
        path = Path(self.temp_path) / "legacy.db"
        seen = datetime(2026, 1, 15, 10)
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE client_migrations (name TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO client_migrations VALUES ('sync_status_v1')")
            conn.execute("""CREATE TABLE maximo (OT TEXT PRIMARY KEY, Descripción TEXT, Nº_de_serie TEXT,
                         Fecha TEXT, Cliente TEXT, Tipo_de_trabajo TEXT, Seguimiento TEXT, Planta TEXT,
                         Activo INTEGER, Ultima_vez_visto TEXT)""")
            conn.execute("INSERT INTO maximo (OT, Activo, Ultima_vez_visto) VALUES ('1', 0, ?)", (seen.isoformat(),))
            conn.commit()
        with patch.object(db, "get_connection", side_effect=lambda: sqlite3.connect(path)):
            db.init_db()
            db.init_db()
            with closing(db.get_connection()) as conn:
                self.assertEqual(conn.execute("SELECT OT, Activo, Ultima_vez_visto, Inactivo_desde FROM maximo").fetchall(),
                                 [("1", 0, seen.isoformat(), None)])
            with patch("time.time", return_value=seen.timestamp() + 3600):
                self.assertEqual(len(db.fetch_data("", "OT", "Todos", inactive_hours=1)), 1)
                self.assertEqual(db.next_inactive_expiry(1), seen.timestamp() + 3600)

    def test_later_import_does_not_restart_grace_for_legacy_inactive_row(self):
        import pandas as pd
        seen = datetime(2026, 1, 15, 10)
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("UPDATE maximo SET Activo=0, Inactivo_desde=NULL, Ultima_vez_visto=? WHERE OT='1'",
                         (seen.isoformat(),))
            conn.commit()
        db.update_database_from_df(pd.DataFrame([
            ("2", "Radio cabina", "002", "2026-02-01", "TMB", "REP", "RETENIDO", "LAB")
        ]))
        with closing(sqlite3.connect(self.path)) as conn:
            row = conn.execute("SELECT Activo, Inactivo_desde, Ultima_vez_visto FROM maximo WHERE OT='1'").fetchone()
        self.assertEqual(row, (0, None, seen.isoformat()))
        with patch("time.time", return_value=seen.timestamp() + 3601):
            self.assertEqual(db.fetch_data("1", "OT", "Todos", inactive_hours=1), [])

    def test_inactive_grace_is_inclusive_and_applies_to_choices_and_search(self):
        seen = datetime(2026, 1, 15, 10)
        end = seen.timestamp() + 3600
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executemany("UPDATE maximo SET Activo=?, Ultima_vez_visto=? WHERE OT=?", [
                (1, None, "1"), (0, seen.isoformat(), "2"),
                (0, seen.astimezone().isoformat(), "3"), (None, None, "4")])
            conn.commit()
        with patch("time.time", return_value=end) as now:
            self.assertEqual(db.next_inactive_expiry(1), end)
            self.assertEqual(len(db.fetch_data("", "OT", "Todos", inactive_hours=1)), 4)
            self.assertIn("OTRO", db.filter_choices(inactive_hours=1)["clients"])
            now.return_value += .001
            self.assertIsNone(db.next_inactive_expiry(1))
            self.assertEqual(db.fetch_data("2,3", "OT", "Todos", inactive_hours=1), [])
            self.assertEqual(db.fetch_data("Radio", "Descripción", "OTRO", inactive_hours=1), [])
            self.assertEqual(db.fetch_data("", "OT", "Todos", {"tracking": ["RETENIDO"]}, inactive_hours=1), [])
            choices = db.filter_choices(inactive_hours=1)
            self.assertNotIn("OTRO", choices["clients"])
            self.assertNotIn("RETENIDO", choices["tracking"])
            self.assertNotIn("Radio taller", choices["equipment"])
            self.assertEqual({row[0] for row in db.fetch_data("", "OT", "Todos", inactive_hours=1)}, {"1", "4"})
        self.assertEqual({ot for ot in self.ids({}) if db.is_inactive_record(ot)}, {"2", "3"})
        self.assertEqual(len(self.ids({})), 4)

    def test_inactive_missing_or_invalid_dates_and_unknown_presence(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("UPDATE maximo SET Activo=0 WHERE OT IN ('1','2')")
            conn.execute("UPDATE maximo SET Ultima_vez_visto='bad-date' WHERE OT='2'")
            conn.execute("UPDATE maximo SET Activo=0, Inactivo_desde='bad-date', Ultima_vez_visto='2099-01-01' WHERE OT='3'")
            conn.commit()
        self.assertIsNone(db.next_inactive_expiry(24))
        for hours in (0, 24):
            self.assertEqual({r[0] for r in db.fetch_data("", "OT", "Todos", inactive_hours=hours)}, {"4"})
            self.assertNotIn("REP", db.filter_choices(inactive_hours=hours)["types"])
        self.assertEqual(len(self.ids({})), 4)

    def test_hiding_keeps_all_records_and_removes_manual_deletion(self):
        import pandas as pd
        db.update_database_from_df(pd.DataFrame([
            ("1", "Radio cabina", "001", "2026-01-01", "TMB", "REP", "EN TALLER", "LAB")
        ]))
        self.assertEqual(len(db.fetch_data("", "OT", "Todos", inactive_hours=0)), 1)
        self.assertEqual(set(self.ids({})), {"1", "2", "3", "4"})
        for name in ("delete_inactive_record", "delete_all_inactive_records", "inactive_record_count"):
            self.assertFalse(hasattr(db, name))

    def test_inactive_tracking_candidates_are_reconciled_safely(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("UPDATE maximo SET Activo = 0, Seguimiento = 'EN TALLER' WHERE OT = '1'")
            conn.execute("UPDATE maximo SET Activo = 0, Seguimiento = 'APPR' WHERE OT = '2'")
            conn.execute("UPDATE maximo SET Activo = 0, Seguimiento = 'RETENIDO' WHERE OT = '3'")
            conn.commit()
        # Row 4 has unknown presence (Activo NULL): it is checked whatever its Seguimiento.
        self.assertEqual(db.inactive_tracking_candidates(), [("4", None), ("2", "APPR"), ("1", "EN TALLER")])
        self.assertTrue(db.apply_reconciled_status("1", " DAR\u00a0SALIDA ", "2026-09-18T10:00:00"))
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT Seguimiento FROM maximo WHERE OT='1'").fetchone()[0], "DAR SALIDA")
            self.assertEqual(conn.execute("SELECT Ultima_comprobacion_estado FROM maximo WHERE OT='1'").fetchone()[0], "2026-09-18T10:00:00")
            self.assertEqual(conn.execute("SELECT Seguimiento FROM maximo WHERE OT='2'").fetchone()[0], "APPR")
        self.assertTrue(db.apply_reconciled_status("2", "DAR SALIDA"))
        # A direct read applies to any row, even one the queue would not visit (RETENIDO, Activo 0).
        self.assertTrue(db.apply_reconciled_status("3", "DAR SALIDA"))

    def test_inactive_pending_warehouse_states_are_checked_until_terminal(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("UPDATE maximo SET Activo=0, Seguimiento='DAR SALIDA', Ultima_comprobacion_estado=NULL WHERE OT='1'")
            conn.execute("UPDATE maximo SET Activo=0, Seguimiento='ISSUE', Ultima_comprobacion_estado=NULL WHERE OT='2'")
            conn.execute("UPDATE maximo SET Activo=1, Seguimiento='DAR SALIDA' WHERE OT='3'")
            conn.execute("UPDATE maximo SET Activo=0, Seguimiento='CLOSE' WHERE OT='4'")
            conn.commit()
        self.assertEqual(db.inactive_tracking_candidates(),[('2','ISSUE'),('1','DAR SALIDA')])
        self.assertEqual(db.inactive_tracking_candidate_count(),2)
        self.assertTrue(db.apply_reconciled_status('1','CLOSE'))
        self.assertTrue(db.apply_reconciled_status('2','ISSUE'))
        self.assertTrue(db.apply_reconciled_status('3','CLOSE'))   # active rows are resolved too
        self.assertTrue(db.apply_reconciled_status('4','ISSUE'))   # and a closure can be reopened
        # CLOSE leaves the queue. An OT verified as still open (outside the listing) respects the
        # 24 h cooldown but is rechecked afterwards, because nothing else will tell that it closed.
        self.assertEqual(db.inactive_tracking_candidates(),[])
        self.assertEqual(db.inactive_tracking_candidates(limit=None,minimum_age_hours=None),[('2','ISSUE'),('4','ISSUE')])
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT Seguimiento,Activo FROM maximo WHERE OT='1'").fetchone(),('CLOSE',0))
            self.assertEqual(conn.execute("SELECT Seguimiento FROM maximo WHERE OT='2'").fetchone(),('ISSUE',))

    def test_expanding_reconciliation_never_makes_warehouse_states_startable(self):
        for status in ('DAR SALIDA','ISSUE','CLOSE'):
            with self.subTest(status=status):
                with closing(sqlite3.connect(self.path)) as conn:
                    conn.execute("UPDATE maximo SET Seguimiento=? WHERE OT='1'",(status,));conn.commit()
                self.assertFalse(db.apply_started_workorder('1'))
                self.assertFalse(db.apply_closed_repair('1'))
                with closing(sqlite3.connect(self.path)) as conn:
                    self.assertEqual(conn.execute("SELECT Seguimiento FROM maximo WHERE OT='1'").fetchone()[0],status)

    def test_explicit_unfiltered_query_includes_recent_observations(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute(
                "UPDATE maximo SET Activo = 0, Seguimiento = 'EN TALLER', Ultima_comprobacion_estado = ? WHERE OT = '1'",
                (datetime.now().isoformat(timespec="seconds"),),
            )
            conn.commit()
        self.assertEqual(db.inactive_tracking_candidates(), [("4", None), ("3", "EN TALLER"), ("2", "RETENIDO")])
        self.assertEqual(db.inactive_tracking_candidates(limit=None, minimum_age_hours=None),
                         [("4", None), ("3", "EN TALLER"), ("2", "RETENIDO"), ("1", "EN TALLER")])

    def test_migration_preserves_original_backup_and_runs_once(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("DELETE FROM client_migrations")
            conn.execute("UPDATE maximo SET Seguimiento = ? WHERE OT='1'", (" DAR\u00a0SALIDA ",))
            before = conn.execute("SELECT * FROM maximo ORDER BY OT").fetchall()
            conn.commit()
        db.init_db()
        backups = list(self.backup_dir.glob("*.db"))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as conn:
            self.assertEqual(conn.execute("SELECT * FROM maximo ORDER BY OT").fetchall(), before)
        with closing(sqlite3.connect(self.path)) as conn:
            after = conn.execute("SELECT * FROM maximo ORDER BY OT").fetchall()
        expected = list(before[0])
        expected[6] = "DAR SALIDA"
        self.assertEqual(after, [tuple(expected)] + before[1:])
        db.init_db()
        self.assertEqual(list(self.backup_dir.glob("*.db")), backups)

    def test_failed_backup_leaves_original_data_and_allows_retry(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("DELETE FROM client_migrations")
            conn.execute("UPDATE maximo SET Seguimiento = ? WHERE OT='1'", ("DAR\u00a0SALIDA",))
            conn.commit()
        with patch.object(db.Path, "mkdir", side_effect=PermissionError("backup blocked")):
            with self.assertRaises(PermissionError):
                db.init_db()
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT Seguimiento FROM maximo WHERE OT='1'").fetchone()[0], "DAR\u00a0SALIDA")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM client_migrations").fetchone()[0], 0)
        db.init_db()
        self.assertEqual(self.ids({"tracking": ["DAR SALIDA"]}), ["1"])

    def test_invisible_spaces_share_choice_and_match_all_rows(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("UPDATE maximo SET Seguimiento = ? WHERE OT = '1'", ("DAR SALIDA",))
            conn.execute("UPDATE maximo SET Seguimiento = ? WHERE OT = '2'", (" DAR\u00a0SALIDA  ",))
            conn.commit()
        self.assertEqual(db.filter_choices()["tracking"].count("DAR SALIDA"), 1)
        self.assertNotIn(" DAR\u00a0SALIDA  ", db.filter_choices()["tracking"])
        self.assertEqual(self.ids({"tracking": ["DAR SALIDA"]}), ["1", "2"])
        self.assertEqual(self.ids({"tracking": ["DAR\u00a0SALIDA"]}), ["1", "2"])
        self.assertEqual(validate_filters({"tracking": ["DAR SALIDA", "DAR\u00a0SALIDA"]})["tracking"], ["DAR SALIDA"])

    def test_equipment_type_and_multiple_tracking(self):
        self.assertEqual(self.ids({"equipment": "cabina radio", "types": ["REP"],
                                   "tracking": ["EN TALLER", "RETENIDO"]}), ["1", "2"])

    def test_advanced_clients_override_simple_client(self):
        self.assertEqual(self.ids({"clients": ["OTRO"], "tracking": ["EN TALLER"]}, "TMB"), ["3"])

    def test_dates_are_inclusive(self):
        self.assertEqual(self.ids({"date_from": "2026-01-01", "date_to": "2026-02-01"}), ["1", "2"])

    def test_empty_and_literal_wildcard(self):
        self.assertEqual(self.ids({"tracking": [""]}), ["4"])
        self.assertEqual(self.ids({"equipment": "%"}), ["4"])

    def test_invalid_dates_and_field_rejected(self):
        for filters in ({"date_from": "2026-02-30"}, {"date_from": "2026-03-01", "date_to": "2026-01-01"}):
            with self.assertRaises(ValueError):
                validate_filters(filters)
        with self.assertRaises(ValueError):
            db.fetch_data("", "OT; DROP TABLE maximo", "Todos")

    def test_choices_and_sql_values(self):
        self.assertIn("", db.filter_choices()["tracking"])
        self.assertEqual(self.ids({"clients": ["TMB' OR 1=1 --"]}), [])
        self.assertEqual(len(self.ids({})), 4)

    def test_profiles_roundtrip_and_delete(self):
        path = Path(self.temp_path) / "profiles.json"
        profile = {"search": "", "search_by": "OT", "client": "TMB",
                   "advanced": {"tracking": ["EN TALLER"]}}
        save_profiles(path, {"TMB pendientes": profile})
        loaded = load_profiles(path)["TMB pendientes"]
        self.assertEqual(self.ids(loaded["advanced"], loaded["client"]), ["1"])
        save_profiles(path, {})
        self.assertEqual(load_profiles(path), {})

    def test_invalid_profile_does_not_replace_existing_file(self):
        path = Path(self.temp_path) / "profiles.json"
        save_profiles(path, {})
        with self.assertRaises(ValueError):
            save_profiles(path, {"bad": {"search_by": "sql"}})
        self.assertEqual(load_profiles(path), {})

    @contextmanager
    def qt_window(self, cfg=None):
        import logging
        import os
        from config import AppConfig
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        with patch("logging.handlers.RotatingFileHandler", return_value=logging.NullHandler()), patch("logging.basicConfig"):
            import ui_qt
        FilterTests.qt_app = ui_qt.QApplication.instance() or ui_qt.QApplication([])
        with ExitStack() as patches:
            patches.enter_context(patch.object(ui_qt, "load_config", return_value=cfg or AppConfig()))
            patches.enter_context(patch.object(ui_qt, "save_config"))
            patches.enter_context(patch.object(ui_qt, "PROFILES_PATH", Path(self.temp_path) / "profiles.json"))
            patches.enter_context(patch.object(ui_qt, "DEVELOPMENT_MODE", False))
            patches.enter_context(patch.object(ui_qt.QTimer, "singleShot"))
            window = ui_qt.MaximoDesktopWindow()
            try:
                yield window, ui_qt
            finally:
                window._column_width_save_timer.stop()
                window._close_finalized = True
                window.close()
                window.deleteLater()
                FilterTests.qt_app.processEvents()

    def test_qt_window_initialization_and_combined_filter(self):
        with self.qt_window() as (window, qt):
            self.assertEqual(window.table.rowCount(), 4)
            self.assertIsNone(window.findChild(qt.QLabel, "developmentMode"))
            window.client_combo.set_options(["TMB", "OTRO"], ["TMB"])
            window.advanced_state["tracking"] = ["EN TALLER"]
            window.refresh_table()
            self.assertEqual(window.table.rowCount(), 1)
            self.assertEqual(window.table.item(0, 1).text(), "1")

    def test_qt_hide_save_restore_search_and_incremental_refresh(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("UPDATE maximo SET Activo=0 WHERE OT='3'")
            conn.commit()
        with self.qt_window() as (window, qt):
            combo = window.inactive_visibility_combo
            self.assertTrue(window.settings_tabs.widget(1).isAncestorOf(combo))
            self.assertFalse(window.inactive_grace_spin.isEnabled())
            window.client_combo.set_options(["TMB", "OTRO"], ["OTRO"])
            combo.setCurrentIndex(combo.findData("hide"))
            self.assertTrue(window.settings_dirty())
            self.assertEqual(window.table.rowCount(), 4)
            self.assertTrue(window.save_settings(show_feedback=False))
            self.assertFalse(window.settings_dirty())
            self.assertEqual(window.table.rowCount(), 0)
            self.assertNotIn("OTRO", window.filter_choices_cache["clients"])
            window.clear_filters()
            self.assertIn("3 resultados", window.result_label.text())
            self.assertFalse(hasattr(window, "delete_all_inactive"))
            self.assertFalse(hasattr(window, "delete_inactive"))
            self.assertFalse(any("Eliminar" in button.text()
                                 for button in window.information_card.findChildren(qt.QPushButton)))
            window.warehouse_row_updated("3", "CLOSE")
            self.assertNotIn("CLOSE", window.filter_choices_cache["tracking"])
            self.assertEqual(window.table.rowCount(), 3)
            window.profiles = {"Otro": {"search": "", "search_by": "OT", "client": "OTRO",
                                        "advanced": validate_filters({})}}
            item = qt.QListWidgetItem("Otro")
            item.setData(qt.Qt.UserRole, "Otro")
            window.load_selected_profile(item)
            self.assertEqual(window.table.rowCount(), 0)
            dialog = qt.AdvancedFiltersDialog(window.filter_choices_cache, window.effective_advanced_filters(), window)
            self.assertEqual(dialog.filters()["clients"], ["OTRO"])
            self.assertIn("sin resultados", dialog.lists["clients"].selectedItems()[0].text())
            dialog.reset()
            self.assertEqual(dialog.filters()["clients"], [])
            window._filter_linked_ot("3")
            self.assertEqual(window.table.rowCount(), 0)
            self.assertIn("oculta", window.status.currentMessage())
            self.assertFalse(window.export_button.isEnabled())
            window._filter_linked_ot("999")
            self.assertIn("no está en el listado local", window.status.currentMessage())
            window._filter_linked_ot("3")
            combo.setCurrentIndex(combo.findData("show"))
            self.assertTrue(window.save_settings(show_feedback=False))
            self.assertEqual(window.table.item(0, 1).text(), "3")
            self.assertIn("OTRO", window.filter_choices_cache["clients"])
            self.assertTrue(db.is_inactive_record("3"))

    def test_qt_grace_expires_while_open_including_during_excel_dialog(self):
        seen = datetime(2026, 1, 15, 10)
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("UPDATE maximo SET Activo=0, Ultima_vez_visto='2026-01-01', Inactivo_desde=? WHERE OT='3'", (seen.isoformat(),))
            conn.execute("UPDATE maximo SET Activo=0, Inactivo_desde=? WHERE OT='2'", (seen.replace(hour=11).isoformat(),))
            conn.commit()
        with self.qt_window() as (window, qt), patch("time.time", return_value=seen.timestamp()) as now:
            combo = window.inactive_visibility_combo
            combo.setCurrentIndex(combo.findData("grace"))
            self.assertTrue(window.inactive_grace_spin.isEnabled())
            window.inactive_grace_spin.setValue(2)
            self.assertTrue(window.save_settings(show_feedback=False))
            self.assertEqual(window.cfg.inactive_hours, 2)
            self.assertTrue(window._inactive_timer.isActive())
            self.assertEqual(window.table.rowCount(), 4)
            with patch.object(window, "_start_task") as task:
                window.start_background_information()
                db.apply_reconciled_status("3", "CLOSE")
                task.call_args.args[1](1)
            self.assertIn("CLOSE", window.filter_choices_cache["tracking"])
            now.return_value += 7201
            window._inactive_timer.timeout.emit()
            self.assertEqual(window.table.rowCount(), 3)
            self.assertNotIn("CLOSE", window.filter_choices_cache["tracking"])
            self.assertNotIn("OTRO", window.filter_choices_cache["clients"])
            self.assertTrue(window._inactive_timer.isActive())
            def choose_path(*args):
                now.return_value += 3600
                return "test.xlsx", ""
            with patch.object(qt.QFileDialog, "getSaveFileName", side_effect=choose_path), \
                 patch.object(qt, "write_workorders_xlsx", return_value=2) as export, \
                 patch.object(qt.QMessageBox, "information"):
                window.export_current_list()
            _, _, rows, index = export.call_args.args
            self.assertEqual({row[index] for row in rows}, {"1", "4"})
            self.assertFalse(window._inactive_timer.isActive())
            self.assertIn("2 resultados", window.result_label.text())
            self.assertEqual({ot for ot in self.ids({}) if db.is_inactive_record(ot)}, {"2", "3"})

    def test_qt_saved_profile_applies_filters_and_can_be_cleared(self):
        with self.qt_window() as (window, qt):
            name = "TMB pendientes"
            profile = {"search": "", "search_by": "OT", "client": "TMB",
                       "advanced": validate_filters({"tracking": ["EN TALLER"]})}
            save_profiles(Path(self.temp_path) / "profiles.json", {name: profile})
            window.refresh_profiles()
            item = window.profile_list.item(0)
            self.assertEqual(item.data(qt.Qt.UserRole), name)
            window.load_selected_profile(item)
            self.assertEqual(window.table.rowCount(), 1)
            self.assertIn("EN TALLER", window.filter_chips.text())
            self.assertEqual(window.current_profile_state()["advanced"]["tracking"], ["EN TALLER"])
            window.clear_filters()
            self.assertEqual(window.table.rowCount(), 4)
            self.assertEqual(window.advanced_state["tracking"], [])

    def test_unchanged_refresh_keeps_cells_sort_and_selection(self):
        with self.qt_window() as (window, qt):
            window.table.sortItems(2, qt.Qt.AscendingOrder)
            window.table.selectRow(1)
            selected=[index.row() for index in window.table.selectionModel().selectedRows()]
            cells=[window.table.item(row,1) for row in range(window.table.rowCount())]
            with patch.object(qt,'QTableWidgetItem',wraps=qt.QTableWidgetItem) as create:
                self.assertFalse(window.refresh_table())
                create.assert_not_called()
            self.assertEqual([window.table.item(row,1) for row in range(window.table.rowCount())],cells)
            self.assertEqual([index.row() for index in window.table.selectionModel().selectedRows()],selected)
            self.assertEqual(window.table.horizontalHeader().sortIndicatorSection(),2)

    def test_filter_with_same_results_clears_selection_without_rebuilding(self):
        with self.qt_window() as (window, qt):
            cell=window.table.item(0,1);window.table.selectRow(0)
            window.search_edit.setText(' ')
            self.assertFalse(window.refresh_table())
            self.assertIs(window.table.item(0,1),cell)
            self.assertFalse(window.table.selectionModel().selectedRows())

    def test_background_refresh_preserves_visible_batch_by_ot(self):
        from PySide6.QtWidgets import QStyleOptionViewItem

        with self.qt_window() as (window, qt):
            window.table.sortItems(3, qt.Qt.AscendingOrder)
            window._workorder_selector._set_rows([
                row for row in range(window.table.rowCount())
                if window.table.item(row, 1).text() in {'1', '2', '3'}
            ])
            self.assertEqual({item.ot for item in window.warehouse_items()}, {'1', '2', '3'})

            with patch.object(window, '_credentials_ready', return_value=True), \
                 patch.object(window, '_start_task') as task, \
                 patch.object(window, 'start_background_information'):
                window.update_now()
                with closing(sqlite3.connect(self.path)) as conn:
                    conn.execute("UPDATE maximo SET Seguimiento='DAR SALIDA' WHERE OT='1'")
                    conn.execute("DELETE FROM maximo WHERE OT='3'")
                    conn.execute("INSERT INTO maximo (OT, Nº_de_serie, Cliente) VALUES ('5', '000', 'TMB')")
                    conn.commit()
                task.call_args.args[1]((1, 1))

            self.assertEqual(window.table.item(0, 1).text(), '5')
            self.assertEqual(window.table.horizontalHeader().sortIndicatorSection(), 3)
            batch = {item.ot: item.status for item in window.warehouse_items()}
            self.assertEqual(batch, {'1': 'DAR SALIDA', '2': 'RETENIDO'})
            row = next(i for i in range(window.table.rowCount()) if window.table.item(i, 1).text() == '1')
            column = window.columns.index('Seguimiento')
            tracking = window.table.item(row, column)
            option = QStyleOptionViewItem()
            window.table.itemDelegate().initStyleOption(option, window.table.model().index(row, column))
            self.assertEqual(option.text, 'Pendiente de salida de almacén')
            self.assertEqual(tracking.toolTip(), 'Pendiente de salida de almacén (ISSUE)')
            self.assertEqual(window._workorder_selector.counter.text(), '2 OTs seleccionadas')
            window.advanced_state['tracking'] = ['RETENIDO']
            window.refresh_table()
            self.assertFalse(window.table.selectionModel().selectedRows())

    def test_priority_reconciliation_obeys_batch_and_cooldown(self):
        with self.qt_window() as (window, qt), \
             patch.object(window, '_credentials_ready', return_value=True), \
             patch.object(window, '_start_task') as task, \
             patch.object(qt, 'read_workorder_information') as reconcile, \
             patch.object(qt.QMessageBox, 'question', return_value=qt.QMessageBox.Yes) as ask:
            window.cfg.set_information("status", 1)
            window.start_priority_information()
            self.assertIn("hasta 1", ask.call_args.args[2])
            task.call_args.args[0](None)
            reconcile.assert_called_once()
            self.assertEqual(reconcile.call_args.kwargs['limit'], 1)
            self.assertEqual(reconcile.call_args.kwargs['preset'], 'status')
            self.assertEqual(reconcile.call_args.kwargs['job_priority'], qt.MANUAL)
            self.assertNotIn('minimum_age_hours', reconcile.call_args.kwargs)
            with patch.object(qt.QMessageBox, 'information'):
                task.call_args.args[1](0)

    def test_settings_pending_counts_follow_saved_results(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("UPDATE maximo SET Activo=1")
            conn.execute("UPDATE maximo SET Activo=0 WHERE OT='1'")
            conn.commit()

        from config import AppConfig
        with self.qt_window(AppConfig(information_preset="full")) as (window, _qt):
            window.navigate_to(1)
            self.assertEqual(db.information_counts('full'), (1, 3))
            self.assertIn('4 OT', window.information_pending_label.text())

            with patch.object(window, '_credentials_ready', return_value=True), \
                 patch.object(window, '_start_task') as task:
                window.refresh_selected_information(('1', '2'))
                db.apply_observed_status('1', 'CLOSE')
                db.apply_fault_description('2', '')
                task.call_args.kwargs['progress'](1, 2, '2')

                self.assertEqual(db.information_counts('full'), (0, 3))
                self.assertIn('3 OT', window.information_pending_label.text())
                db.apply_detailed_description('2', '', '')
                task.call_args.kwargs['progress'](2, 2, '2')
                self.assertIn('2 OT', window.information_pending_label.text())
                task.call_args.args[1](3)

    def test_zero_count_update_still_refreshes_presence_and_last_seen(self):
        with self.qt_window() as (window, qt):
            with patch.object(window,'_credentials_ready',return_value=True), \
                 patch.object(window,'_start_task') as task, \
                 patch.object(window,'start_background_information'):
                window.update_now()
                with closing(sqlite3.connect(self.path)) as conn:
                    conn.execute("UPDATE maximo SET Activo=0,Ultima_vez_visto='2026-11-10T12:00:00' WHERE OT='1'")
                    conn.commit()
                task.call_args.args[1]((0,0))
            row=next(r for r in range(window.table.rowCount()) if window.table.item(r,1).text()=='1')
            self.assertIn('No activo',window.table.item(row,0).text())
            self.assertEqual(window.table.item(row,9).text(),'10/11/2026 12:00')

    def test_theme_recolors_existing_cells_without_sql_or_selection_loss(self):
        with self.qt_window() as (window, qt):
            previous=qt.ACTIVE_THEME
            try:
                cells=[window.table.item(row,1) for row in range(window.table.rowCount())]
                window.table.selectRow(1)
                selected=[index.row() for index in window.table.selectionModel().selectedRows()]
                with qt.QSignalBlocker(window.theme_combo):
                    window.theme_combo.setCurrentIndex(window.theme_combo.findData('dark' if previous!='dark' else 'light'))
                with patch.object(qt,'fetch_data') as fetch:
                    window.preview_theme()
                    fetch.assert_not_called()
                self.assertEqual([window.table.item(row,1) for row in range(window.table.rowCount())],cells)
                self.assertEqual([index.row() for index in window.table.selectionModel().selectedRows()],selected)
                for row in range(window.table.rowCount()):
                    active=window.table.item(row,0).data(qt.Qt.UserRole+2)
                    self.assertEqual(window.table.item(row,1).foreground().color().name(),qt.QColor(qt.ACTIVE_COLORS['text' if active==1 else 'inactive']).name())
            finally:qt.apply_application_theme(self.qt_app,previous)

    def test_visible_data_and_display_options_invalidate_snapshot(self):
        with self.qt_window() as (window, qt):
            with closing(sqlite3.connect(self.path)) as conn:
                conn.execute("UPDATE maximo SET Descripción='Nueva descripción',Descripcion_detallada_texto='Detalle' WHERE OT='1'")
                conn.commit()
            self.assertTrue(window.refresh_table())
            row=next(r for r in range(window.table.rowCount()) if window.table.item(r,1).text()=='1')
            self.assertEqual(window.table.item(row,2).text(),'Nueva descripción')
            window.cfg.set_information('full', 5)
            window.cfg.table_hidden_columns = ['Avería']
            self.assertTrue(window.refresh_table())
            row=next(r for r in range(window.table.rowCount()) if window.table.item(r,1).text()=='1')
            self.assertFalse(window.table.item(row,2).icon().isNull())
            window.cfg.table_hidden_columns = []
            self.assertTrue(window.refresh_table())
            row=next(r for r in range(window.table.rowCount()) if window.table.item(r,1).text()=='1')
            self.assertTrue(window.table.item(row,2).icon().isNull())
            self.assertFalse(window.table.item(row,10).icon().isNull())
            window._set_column_visible(window.columns[10], False)
            row = next(r for r in range(window.table.rowCount()) if window.table.item(r, 1).text() == '1')
            self.assertTrue(window.table.isColumnHidden(10))
            self.assertFalse(window.table.item(row, 2).icon().isNull())

    def test_incremental_change_then_database_reversion_cannot_leave_stale_cell(self):
        with self.qt_window() as (window, qt):
            with closing(sqlite3.connect(self.path)) as conn:
                conn.execute("UPDATE maximo SET Seguimiento='CLOSE' WHERE OT='1'");conn.commit()
            window.warehouse_row_updated('1','CLOSE')
            with closing(sqlite3.connect(self.path)) as conn:
                conn.execute("UPDATE maximo SET Seguimiento='EN TALLER' WHERE OT='1'");conn.commit()
            self.assertTrue(window.refresh_table())
            row=next(r for r in range(window.table.rowCount()) if window.table.item(r,1).text()=='1')
            self.assertEqual(window.table.item(row,7).text(),'EN TALLER')

    def test_clearing_client_and_changing_profile_query_refresh_once(self):
        with self.qt_window() as (window, qt):
            window.client_combo.set_options(['TMB','OTRO'],['TMB'])
            window.refresh_table()
            with patch.object(window,'refresh_table',wraps=window.refresh_table) as refresh:
                window.clear_filters();self.assertEqual(refresh.call_count,1)
            window.profiles={'Serial':{'search':'001','search_by':'Nº_de_serie','client':'Todos','advanced':validate_filters({})}}
            item=qt.QListWidgetItem('Serial');item.setData(qt.Qt.UserRole,'Serial')
            with qt.QSignalBlocker(window.search_by_combo):
                window.search_by_combo.setCurrentIndex(window.search_by_combo.findData('OT'))
            with patch.object(window,'refresh_table',wraps=window.refresh_table) as refresh:
                window.load_selected_profile(item);self.assertEqual(refresh.call_count,1)
            self.assertEqual(window.table.rowCount(),1)
