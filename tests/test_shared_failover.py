"""T0 only: temporary folders play primary/backup; "offline" is a renamed directory."""
import tests
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import logging
import os
import sqlite3
from unittest import TestCase
from unittest.mock import Mock, patch

import db
import shared_replica
import shared_updater as worker
import updater
from shared_cache import CacheBusy, CacheUnavailable, SharedCache, atomic_json, exclusive, utc_now
from shared_replica import SharedRoute, routed_write
from tests import test_filters as fixtures
from tests.test_support import temporary_directory


def take_down(path):
    path.rename(path.with_name(path.name + ".offline"))


def bring_up(path):
    path.with_name(path.name + ".offline").rename(path)


def state_event(status, seconds=0, serial="S"):
    observed = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="microseconds")
    return {"serial": serial, "observed_at": observed, "status": status}


def put(folder, name, event):
    (folder / "cambios-estado").mkdir(exist_ok=True)
    atomic_json(folder / "cambios-estado" / (name + ".json"), event)


def get(folder, name):
    path = folder / "cambios-estado" / (name + ".json")
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


class RouteCase(TestCase):
    def setUp(self):
        self.temp = temporary_directory()
        self.root = Path(self.temp.__enter__())
        self.addCleanup(self.temp.__exit__, None, None, None)
        self.primary, self.backup = self.root / "primary", self.root / "backup"
        self.primary.mkdir()
        self.backup.mkdir()
        shared_replica._announced.clear()
        for name in ("REPLICA_SECONDS", "RECOVERY_SECONDS", "AVAILABILITY_SECONDS"):
            self.enterContext(patch.object(shared_replica, name, 0))

    def route(self):
        return SharedRoute(self.primary, self.backup)


class FailoverRouteTests(RouteCase):
    def test_backup_down_at_startup_works_with_primary_and_keeps_coordination_there(self):
        take_down(self.backup)
        first, second = self.route(), self.route()
        self.assertEqual((first.resolve(), second.resolve()), (self.primary, self.primary))
        state = json.loads((self.primary / "coordinacion/ruta.json").read_text(encoding="utf-8"))
        self.assertEqual(state["active"], "primary")
        self.assertFalse(self.backup.exists(), "an offline folder must never be recreated")
        with first.write(self.primary):
            with self.assertRaises(CacheBusy), second.write(self.primary):
                self.fail("The lock must exclude the second client")
        with second.write(self.primary):
            pass

    def test_primary_down_at_startup_uses_backup_and_both_clients_agree(self):
        take_down(self.primary)
        first, second = self.route(), self.route()
        self.assertEqual((first.resolve(), second.resolve()), (self.backup, self.backup))
        self.assertEqual(json.loads((self.backup / "coordinacion/ruta.json").read_text("utf-8"))["active"], "backup")
        with self.assertRaises(CacheBusy), first.write(self.primary):
            self.fail("Nobody writes to the unavailable folder")
        with second.write(self.backup):
            pass

    def test_both_down_is_unavailable_and_recovers_when_one_returns(self):
        take_down(self.primary)
        take_down(self.backup)
        with self.assertRaises(CacheUnavailable):
            self.route()
        bring_up(self.backup)
        self.assertEqual(self.route().resolve(), self.backup)

    def test_same_folder_for_both_roles_is_rejected(self):
        with self.assertRaises(CacheUnavailable):
            SharedRoute(self.primary, self.primary)

    def test_backup_dropping_mid_session_is_followed_without_error(self):
        route = self.route()
        self.assertEqual(route.resolve(), self.primary)
        take_down(self.backup)
        real = shared_replica._available
        # The caller still believed the backup was online when it asked for the lock.
        with patch.object(shared_replica, "_available",
                          side_effect=[True, True] + [real(self.primary), False] * 5):
            with route.write(self.primary):
                put(self.primary, "1", state_event("APPR"))
        with route.write(self.primary):
            put(self.primary, "2", state_event("APPR"))
        self.assertEqual(route.resolve(), self.primary)

    def test_reservations_follow_the_surviving_folder(self):
        cache = SharedCache(self.primary, self.root / "client")
        cache.route = self.route()
        take_down(self.backup)
        with cache.reserve(("averias", "estados"), "1"):
            with self.assertRaises(CacheBusy), cache.reserve("averias", "1"):
                self.fail("A second client must not visit the same OT")
        self.assertTrue((self.primary / "coordinacion/reservas/averias/1.lock").is_file())

    def test_exclusive_survives_a_lock_that_cannot_be_released(self):
        # The share dropped while held: closing the handle is enough.
        target = "msvcrt.locking" if os.name == "nt" else "fcntl.flock"
        with patch(target, side_effect=[None, OSError("sin conexión")]):
            with exclusive(self.root / "x.lock"):
                pass

    def test_primary_dropping_mid_session_moves_everyone_to_backup(self):
        first, second = self.route(), self.route()
        self.assertEqual(first.resolve(), self.primary)
        take_down(self.primary)
        with self.assertRaises(CacheBusy), first.write(self.primary):
            self.fail("A stale writer must never publish to the old root")
        self.assertEqual((first.resolve(), second.resolve()), (self.backup, self.backup))

    def test_backup_return_receives_what_the_primary_wrote_alone(self):
        route = self.route()
        route.resolve()
        take_down(self.backup)
        with route.write(self.primary):
            put(self.primary, "1", state_event("APPR"))
        route.maintain()  # one folder only: nothing to synchronize, no error
        bring_up(self.backup)
        activity = []
        route.maintain(activity.append)
        self.assertEqual(activity, [True, False])
        self.assertEqual(get(self.backup, "1")["status"], "APPR")
        state = json.loads((self.backup / "coordinacion/ruta.json").read_text("utf-8"))
        self.assertNotIn("degraded", state)
        self.assertEqual(state["active"], "primary")

    def test_primary_return_merges_both_ways_newest_wins_and_is_idempotent(self):
        route = self.route()
        route.resolve()
        put(self.primary, "10", state_event("APPR", -30))
        route.maintain()
        take_down(self.primary)
        self.assertEqual(route.resolve(), self.backup)
        with route.write(self.backup):
            put(self.backup, "10", state_event("CLOSE", 5))   # newer than the primary copy
            put(self.backup, "20", state_event("INPRG"))       # only in the backup
        # The primary comes back with its own work too (another PC wrote while unreachable here).
        bring_up(self.primary)
        put(self.primary, "30", state_event("WAPPR"))
        put(self.primary, "40", state_event("APPR", 60))
        put(self.backup, "40", state_event("CAN", 10))         # the primary's copy is newer
        route.maintain()
        self.assertEqual(route.resolve(), self.primary)
        for folder in (self.primary, self.backup):
            self.assertEqual([get(folder, ot)["status"] for ot in ("10", "20", "30", "40")],
                             ["CLOSE", "INPRG", "WAPPR", "APPR"])
        before = {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("cambios-estado/*.json")}
        route.maintain()
        after = {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("cambios-estado/*.json")}
        self.assertEqual(before, after)

    def test_alternating_outages_never_lose_a_write(self):
        route = self.route()
        route.resolve()
        take_down(self.primary)
        route.resolve()
        put(self.backup, "1", state_event("APPR"))
        take_down(self.backup)
        bring_up(self.primary)
        self.assertEqual(route.resolve(), self.primary)
        put(self.primary, "2", state_event("APPR"))
        bring_up(self.backup)
        route.maintain()
        for folder in (self.primary, self.backup):
            self.assertEqual({ot for ot in ("1", "2") if get(folder, ot)}, {"1", "2"})
        self.assertEqual(route.resolve(), self.primary)

    def test_exact_ties_converge_to_the_same_record_in_both_folders(self):
        route = self.route()
        route.resolve()
        stamp = utc_now()
        put(self.primary, "5", {"serial": "S", "observed_at": stamp, "status": "A"})
        put(self.backup, "5", {"serial": "S", "observed_at": stamp, "status": "BB"})
        route.maintain()
        self.assertEqual(get(self.primary, "5"), get(self.backup, "5"))

    def test_two_clients_elect_the_same_route_in_every_availability(self):
        for primary_up, backup_up, expected in ((True, True, "primary"), (True, False, "primary"),
                                                (False, True, "backup")):
            with self.subTest(primary=primary_up, backup=backup_up):
                with temporary_directory() as folder:
                    base = Path(folder)
                    primary, backup = base / "p", base / "b"
                    primary.mkdir()
                    backup.mkdir()
                    if not primary_up:
                        take_down(primary)
                    if not backup_up:
                        take_down(backup)
                    first, second = SharedRoute(primary, backup), SharedRoute(primary, backup)
                    wanted = primary if expected == "primary" else backup
                    self.assertEqual((first.resolve(), second.resolve()), (wanted, wanted))
                    with first.write(wanted):
                        with self.assertRaises(CacheBusy), second.write(wanted):
                            self.fail("Only one writer at a time")

    def test_one_warning_line_per_outage_without_traceback(self):
        take_down(self.backup)
        with self.assertLogs(level="WARNING") as logs:
            for _ in range(5):
                route = self.route()
                route.resolve()
                route.maintain()
            logging.warning("marcador")
        lines = [r for r in logs.records if "respaldo no disponible" in r.getMessage()]
        self.assertEqual(len(lines), 1)
        self.assertIn("se trabaja con la principal", lines[0].getMessage())
        self.assertIsNone(lines[0].exc_info)
        bring_up(self.backup)
        self.route().resolve()
        take_down(self.backup)
        with self.assertLogs(level="WARNING") as again:
            self.route().resolve()
        self.assertEqual(len([r for r in again.records if "respaldo no disponible" in r.getMessage()]), 1)

    def test_both_down_logs_once(self):
        take_down(self.primary)
        take_down(self.backup)
        with self.assertLogs(level="WARNING") as logs:
            for _ in range(4):
                with self.assertRaises(CacheUnavailable):
                    self.route()
        self.assertEqual(len(logs.records), 1)
        self.assertIsNone(logs.records[0].exc_info)


class LegacyCompatibilityTests(RouteCase):
    """A v1.7.x client reads ``backup/coordinacion/ruta.json`` and locks ``ruta.lock`` there."""

    def legacy_state(self):
        state = json.loads((self.backup / "coordinacion/ruta.json").read_text("utf-8"))
        assert (Path(state["primary"]), Path(state["backup"])) == (self.primary, self.backup)
        assert state["active"] in ("primary", "backup")
        return state

    def test_existing_v17_record_is_accepted_and_kept_readable(self):
        (self.backup / "coordinacion").mkdir()
        atomic_json(self.backup / "coordinacion/ruta.json",
                    dict(primary=str(self.primary), backup=str(self.backup), active="backup",
                         switched_at=utc_now()))
        route = self.route()
        self.assertEqual(route.resolve(), self.backup)          # honours a legacy failover in progress
        route.maintain()
        self.assertEqual(route.resolve(), self.primary)
        state = self.legacy_state()
        self.assertEqual(state["active"], "primary")
        self.assertTrue({"primary", "backup", "active", "replicated_at"} <= set(state))

    def test_legacy_lock_in_the_backup_excludes_new_clients(self):
        route = self.route()
        route.resolve()
        with exclusive(self.backup / "coordinacion/ruta.lock"):
            with self.assertRaises(CacheBusy), route.write(self.primary):
                self.fail("A v1.7 writer holding the backup lock must exclude this client")

    def test_state_written_during_an_outage_is_valid_for_a_legacy_client(self):
        take_down(self.backup)
        self.route().resolve()
        bring_up(self.backup)
        route = self.route()
        route.maintain()
        self.assertEqual(route.resolve(), self.primary)
        state = self.legacy_state()
        self.assertEqual(state["active"], "primary")
        # Extra keys are ignored by v1.7 (it only reads primary, backup and active, and rewrites the dict).
        self.assertTrue(set(state) - {"primary", "backup", "active", "switched_at", "replicated_at"} <= {"route_at"})

    def test_a_record_for_another_pair_is_still_rejected_on_the_backup(self):
        (self.backup / "coordinacion").mkdir()
        atomic_json(self.backup / "coordinacion/ruta.json",
                    dict(primary=str(self.root / "otra"), backup=str(self.backup), active="primary"))
        with self.assertRaises(CacheUnavailable):
            self.route().resolve()

    def test_a_stale_record_for_another_pair_on_the_primary_is_ignored(self):
        (self.primary / "coordinacion").mkdir()
        atomic_json(self.primary / "coordinacion/ruta.json",
                    dict(primary=str(self.primary), backup=str(self.root / "otro"), active="backup"))
        take_down(self.backup)
        self.assertEqual(self.route().resolve(), self.primary)

    def test_data_record_formats_are_unchanged(self):
        route = self.route()
        route.resolve()
        cache = SharedCache(self.primary, self.root / "client")
        cache.route = route
        identity = {"serial": "S", "site": "LAB-BAD"}
        cache.publish("estados", "1", identity, {"status": worker.checked("CLOSE")})
        record = json.loads((self.primary / "datos/maximo-indra/LAB-BAD/estados/1.json").read_text("utf-8"))
        self.assertEqual(set(record), {"schema", "kind", "ot", "identity", "observed_at",
                                       "consultation_id", "producer", "fields"})
        route.maintain()
        copied = json.loads((self.backup / "datos/maximo-indra/LAB-BAD/estados/1.json").read_text("utf-8"))
        self.assertEqual(copied, record)


class DirectFixture(RouteCase):
    """Database fixture with Maximo and the browser mocked (shared by the direct and manual tests)."""

    def setUp(self):
        super().setUp()
        self.fixture = fixtures.FilterTests("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            conn.execute("UPDATE maximo SET Planta='LAB-BAD', Activo=1")
            conn.commit()
        self.enterContext(patch("shared_cache.enabled", return_value=True))
        self.enterContext(patch("shared_workflow.enabled", return_value=True))
        self.enterContext(patch.object(updater, "open_information_record"))
        self.enterContext(patch.object(updater, "open_workorders_app"))
        self.enterContext(patch.object(worker, "verify_identity"))
        self.enterContext(patch.object(updater, "_new_background_browser", return_value=(Mock(), None)))
        self.enterContext(patch.object(updater, "_close_background_browser"))
        self.reads = self.enterContext(patch.object(updater, "read_workorder_fault_description",
                                                    side_effect=lambda driver, ot, **kw: f"avería {ot}"))
        self.enterContext(patch.object(updater, "read_workorder_detailed_description",
                                       side_effect=lambda driver, ot, **kw: (f"detalle {ot}", f"<p>{ot}</p>")))
        self.enterContext(patch.object(updater, "read_workorder_status", return_value="APPR"))
        self.enterContext(patch.object(updater, "read_status_change_time", return_value=None))
        self.client = self.root / "client"

    def open_real(self):
        route = self.route()
        cache = SharedCache(route.resolve(), self.client)
        cache.route = route
        return cache

    def pending(self):
        with closing(db.get_connection()) as conn:
            return sorted(key for key, in conn.execute(
                "SELECT key FROM shared_history_state WHERE key GLOB 'informacion:*'"))


class DirectModeTests(DirectFixture):
    def test_both_folders_down_reads_maximo_with_the_normal_budget_and_saves_locally(self):
        take_down(self.primary)
        take_down(self.backup)
        with patch.object(worker, "open_cache", side_effect=worker.CacheUnavailable("sin carpetas")):
            updater.read_workorder_information("full", limit=2)
        self.assertEqual([call.args[1] for call in self.reads.call_args_list], ["4", "3"])
        self.assertEqual(db.get_fault_description("4"), "avería 4")
        self.assertEqual(db.get_fault_description("3"), "avería 3")
        self.assertEqual(db.get_fault_description("2"), "")
        self.assertEqual({key.rsplit(":", 1)[0] for key in self.pending()}, {"informacion:4", "informacion:3"})
        self.assertTrue({"informacion:4:fault", "informacion:3:detail"} <= set(self.pending()))

    def test_one_folder_down_keeps_using_the_other_one(self):
        take_down(self.backup)
        cache = self.open_real()
        with patch.object(worker, "open_cache", return_value=cache):
            updater.read_workorder_information("full", limit=1)
        self.assertEqual(self.pending(), [])
        fields = cache.read("averias", "4", worker.local_identity("4"))["fields"]
        self.assertEqual(set(fields), {"fault", "detail"})

    def test_a_folder_dropping_mid_batch_does_not_stop_it(self):
        first = self.open_real()

        def flaky(cache, item, identity, can_query):
            if item.ot == "2":
                raise FileNotFoundError("carpeta desconectada")
            return nullcontext(({}, True))

        with patch.object(worker, "open_cache", side_effect=[first, worker.CacheUnavailable("todo caído")]), \
             patch.object(worker, "cached_information", side_effect=flaky):
            updater.read_workorder_information("full", limit=3)
        self.assertEqual([call.args[1] for call in self.reads.call_args_list], ["4", "3", "1"])   # most recent first; the 3-visit budget still holds
        # OT 4 and 3 were published before the folder dropped. Nothing was read for OT 2, so nothing
        # is queued for it; the verified read after the drop (OT 1) is.
        self.assertNotIn("informacion:2:fault", self.pending())
        self.assertNotIn("informacion:3:fault", self.pending())
        self.assertIn("informacion:1:fault", self.pending())
        self.assertEqual(db.get_fault_description("3"), "avería 3")
        self.assertEqual(db.get_fault_description("1"), "avería 1")

    def test_one_folder_returning_receives_the_pending_reads_idempotently(self):
        with patch.object(worker, "open_cache", side_effect=worker.CacheUnavailable("sin carpetas")):
            updater.read_workorder_information("full", limit=1)
        self.assertTrue({"informacion:4:fault", "informacion:4:detail"} <= set(self.pending()))
        take_down(self.primary)                      # only the backup comes back
        cache = self.open_real()
        self.assertEqual(cache.root, self.backup)
        from shared_workflow import sync_states
        with patch.object(worker, "open_cache", return_value=cache):
            sync_states(cache)
        self.assertEqual(self.pending(), [])
        identity = worker.local_identity("4")
        self.assertEqual(set(cache.read("averias", "4", identity)["fields"]), {"fault", "detail"})
        record = (self.backup / "datos/maximo-indra/LAB-BAD/averias/4.json").read_bytes()
        db.apply_fault_description("4", "avería local", "2020-01-01T00:00:00", force=True)
        from shared_history import flush_information, queue_information
        queue_information("4", ["fault"])
        flush_information(cache)   # the shared observation is newer than the local one: untouched
        self.assertEqual((self.backup / "datos/maximo-indra/LAB-BAD/averias/4.json").read_bytes(), record)
        self.assertEqual(self.pending(), [])

    def test_a_newer_observation_from_another_client_is_not_overwritten(self):
        db.apply_fault_description("1", "local", "2020-01-01T00:00:00", force=True)
        cache = self.open_real()
        identity = worker.local_identity("1")
        theirs = worker.checked("de otro cliente")
        cache.publish("averias", "1", identity, {"fault": theirs})
        from shared_history import flush_information, queue_information
        queue_information("1", ["fault"])
        flush_information(cache)
        self.assertEqual(cache.read("averias", "1", identity)["fields"]["fault"]["text"], "de otro cliente")

    def test_pending_reads_survive_while_no_folder_answers(self):
        db.apply_fault_description("1", "local", datetime.now().isoformat(), force=True)
        from shared_history import flush_information, queue_information
        queue_information("1", ["fault"])
        cache = self.open_real()
        take_down(self.primary)
        take_down(self.backup)
        flush_information(cache)
        self.assertEqual(self.pending(), ["informacion:1:fault"])
        bring_up(self.primary)
        bring_up(self.backup)
        flush_information(self.open_real())
        self.assertEqual(self.pending(), [])

    def test_full_recovery_replicates_pending_reads_to_both_folders(self):
        with patch.object(worker, "open_cache", side_effect=worker.CacheUnavailable("sin carpetas")):
            updater.read_workorder_information("full", limit=1)
        take_down(self.primary)
        cache = self.open_real()
        from shared_workflow import sync_states
        sync_states(cache)                           # backup alone receives the dump
        bring_up(self.primary)
        cache.route.maintain()
        for folder in (self.primary, self.backup):
            self.assertTrue((folder / "datos/maximo-indra/LAB-BAD/averias/4.json").is_file())
        self.assertEqual(cache.route.resolve(), self.primary)

    def test_listing_downloads_from_maximo_when_no_folder_answers(self):
        import pandas as pd
        frame = pd.DataFrame([["1", "a", "b", "c", "d", "e", "f", "LAB-BAD"]])
        with patch.object(worker, "open_cache", side_effect=worker.CacheUnavailable("sin carpetas")), \
             patch.object(updater, "_download_listing", return_value=(frame, utc_now())) as download:
            result, observed = updater._listing_for_update(True, None)
        download.assert_called_once()
        self.assertIs(result, frame)

    def test_listing_publication_failure_is_not_fatal(self):
        import pandas as pd
        frame = pd.DataFrame([["1", "a", "b", "c", "d", "e", "f", "LAB-BAD"]])
        cache = self.open_real()
        with patch.object(worker, "open_cache", return_value=cache), \
             patch.object(updater, "_download_listing", return_value=(frame, utc_now())), \
             patch("shared_workflow.publish_list", side_effect=CacheUnavailable("cayó")):
            result, observed = updater._listing_for_update(True, None)
        self.assertEqual(result.shape[0], 1)

    def test_busy_coordination_postpones_instead_of_reading_directly(self):
        with patch.object(worker, "open_cache", side_effect=CacheBusy("ocupado")):
            self.assertEqual(updater.read_workorder_information("full", limit=1), 0)
        self.reads.assert_not_called()

    # --- review round: direct-mode identity, publication on a route change, raw merge -------------

    def test_route_change_during_publication_queues_the_finished_read(self):
        cache = self.open_real()
        busy = CacheBusy("La carpeta activa ha cambiado; se retomará en el siguiente ciclo.")
        with patch.object(worker, "open_cache", return_value=cache), \
             patch.object(SharedCache, "publish_information", side_effect=busy), \
             self.assertLogs(level="INFO") as logs:
            updater.read_workorder_information("full", limit=1)
        text = "\n".join(record.getMessage() for record in logs.records)
        self.assertIn("Ruta compartida cambiada", text)
        self.assertNotIn("reservada por otro cliente", text)
        self.assertIn("informacion:4:fault", self.pending())
        self.assertEqual(db.get_fault_description("4"), "avería 4")

    def test_a_reserved_ot_still_says_reserved_and_queues_nothing(self):
        cache = self.open_real()
        with cache.reserve(("averias", "estados"), "4"), patch.object(worker, "open_cache", return_value=cache), \
             self.assertLogs(level="INFO") as logs:
            updater.read_workorder_information("full", limit=1)
        self.assertIn("reservada por otro cliente", "\n".join(r.getMessage() for r in logs.records))
        self.assertEqual(self.pending(), [])

    def test_direct_mode_discards_a_read_whose_form_does_not_match(self):
        worker.verify_identity.side_effect = ValueError("otra ficha")
        with patch.object(worker, "open_cache", side_effect=worker.CacheUnavailable("sin carpetas")):
            updater.read_workorder_information("full", limit=1)
        self.assertEqual(db.get_fault_description("4"), "")
        self.assertEqual(self.pending(), [])

    def test_direct_mode_reads_but_never_queues_an_ot_without_serial(self):
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            conn.execute('UPDATE maximo SET "Nº_de_serie"=NULL WHERE OT=?', ("4",))
            conn.commit()
        with patch.object(worker, "open_cache", side_effect=worker.CacheUnavailable("sin carpetas")):
            updater.read_workorder_information("full", limit=1)
        self.assertEqual(db.get_fault_description("4"), "avería 4")
        self.assertEqual(self.pending(), [])

    def test_flush_never_rewrites_a_record_with_a_different_identity(self):
        cache = self.open_real()
        other = {"serial": "OTRO", "site": "LAB-BAD"}
        cache.publish("averias", "1", other, {"fault": worker.checked("ajeno")})
        path = self.primary / "datos/maximo-indra/LAB-BAD/averias/1.json"
        before = path.read_bytes()
        db.apply_fault_description("1", "local", datetime.now().isoformat(), force=True)
        from shared_history import flush_information, queue_information
        queue_information("1", ["fault"])
        flush_information(cache)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.pending(), [])

    def test_flush_merges_on_the_raw_record_even_when_read_rejects_it(self):
        cache = self.open_real()
        identity = worker.local_identity("1")
        past = worker.checked("detalle ajeno", html="<p>x</p>")
        future = dict(worker.checked("avería futura"),
                      observed_at=(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat())
        record = {"schema": 1, "kind": "averias", "ot": "1", "identity": identity, "observed_at": future["observed_at"],
                  "consultation_id": "c", "producer": {}, "fields": {"detail": past, "fault": future}}
        path = self.primary / "datos/maximo-indra/LAB-BAD/averias/1.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(path, record)
        self.assertIsNone(cache.read("averias", "1", identity))      # the clock makes read() refuse it
        db.apply_fault_description("1", "local", datetime.now().isoformat(), force=True)
        from shared_history import flush_information, queue_information
        queue_information("1", ["fault"])
        flush_information(cache)
        fields = json.loads(path.read_text("utf-8"))["fields"]
        self.assertEqual(fields["detail"], past)                      # preserved, not rewritten away
        self.assertEqual(fields["fault"]["text"], "local")            # a far-future stamp does not win

    def test_a_marker_queued_during_the_flush_is_not_deleted(self):
        cache = self.open_real()
        db.apply_fault_description("1", "local", datetime.now().isoformat(), force=True)
        from shared_history import flush_information, queue_information
        queue_information("1", ["fault"])
        original = SharedCache.publish_information

        def publish_and_requeue(self_, *args, **kwargs):
            original(self_, *args, **kwargs)
            queue_information("1", ["fault"])      # a newer read arrives meanwhile

        with patch.object(SharedCache, "publish_information", publish_and_requeue):
            flush_information(cache)
        self.assertEqual(self.pending(), ["informacion:1:fault"])
        flush_information(cache)
        self.assertEqual(self.pending(), [])


class HardeningRouteTests(RouteCase):
    def test_availability_is_probed_once_per_operation_window(self):
        with patch.object(shared_replica, "AVAILABILITY_SECONDS", 30), \
             patch.object(shared_replica, "_available", wraps=shared_replica._available) as probe:
            route = self.route()
            route.resolve()
            with route.write(self.primary):
                pass
            with route.locked("reservas/x.lock"):
                pass
            route.control
            route.maintain()
        self.assertEqual(probe.call_count, 2)   # one probe per folder, however many steps

    def test_a_dropped_folder_invalidates_the_cached_probe(self):
        with patch.object(shared_replica, "AVAILABILITY_SECONDS", 30):
            route = self.route()
            route.resolve()
            take_down(self.backup)
            with route.write(self.primary):      # the stale view fails to lock, re-probes, follows
                put(self.primary, "1", state_event("APPR"))
            self.assertEqual(route.resolve(), self.primary)

    def test_future_observations_never_win_a_merge(self):
        route = self.route()
        route.resolve()
        put(self.backup, "7", state_event("FUTURO", 3600))
        put(self.primary, "7", state_event("AHORA"))
        route.maintain()
        self.assertEqual((get(self.primary, "7")["status"], get(self.backup, "7")["status"]), ("AHORA", "AHORA"))

    def test_a_far_future_route_stamp_does_not_mute_maintenance(self):
        route = self.route()
        route.resolve()
        state = json.loads((self.backup / "coordinacion/ruta.json").read_text("utf-8"))
        state["replicated_at"] = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        for folder in (self.backup, self.primary):
            atomic_json(folder / "coordinacion/ruta.json", state)
        put(self.primary, "9", state_event("APPR"))
        with patch.object(shared_replica, "REPLICA_SECONDS", 900):
            route.maintain()
        self.assertIsNotNone(get(self.backup, "9"))

    def test_a_failing_leg_does_not_block_the_other_nor_the_return(self):
        route = self.route()
        route.resolve()
        take_down(self.backup)
        route.resolve()
        bring_up(self.backup)
        put(self.primary, "3", state_event("APPR"))
        real = shared_replica.replicate

        def one_leg_fails(source, destination):
            if source == self.backup:
                raise OSError("pierna caída")
            real(source, destination)

        with patch.object(shared_replica, "replicate", one_leg_fails):
            with self.assertRaises(OSError):
                route.maintain()
        self.assertIsNotNone(get(self.backup, "3"))                       # the other leg ran
        self.assertTrue(route._plan(True, True)[0].get("degraded"))        # not declared converged
        route.maintain()
        self.assertNotIn("degraded", route._plan(True, True)[0])
