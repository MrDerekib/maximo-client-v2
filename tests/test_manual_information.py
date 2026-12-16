"""T0: the manual refresh is the background pipeline (reserve, verify, publish) minus the cache."""
import tests
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from unittest.mock import patch

import db
import shared_updater as worker
import updater
from shared_cache import CacheBusy, CacheUnavailable, SharedCache
from tests.test_shared_failover import DirectFixture, bring_up, take_down


class ManualInformationTests(DirectFixture):
    def run_manual(self, ots=("1",), cache=None, **kwargs):
        outcomes = {}
        opener = (patch.object(worker, "open_cache", return_value=cache) if cache is not None
                  else patch.object(worker, "open_cache", side_effect=CacheUnavailable("sin carpetas")))
        with opener:
            completed = updater.read_workorder_information(
                "off", force_ots=list(ots), outcomes=outcomes, **kwargs)
        return completed, outcomes

    def shared_fields(self, cache, kind, ot="1"):
        return (cache.read(kind, ot, worker.local_identity(ot)) or {}).get("fields", {})

    def test_reads_everything_even_when_the_cache_is_fresh_and_publishes_the_newer_read(self):
        cache = self.open_real()
        identity = worker.local_identity("1")
        cache.publish("averias", "1", identity, {"fault": worker.checked("vieja")})
        cache.publish("estados", "1", identity, {"status": worker.checked("OLDSTATUS")})
        completed, outcomes = self.run_manual(cache=cache)
        self.assertEqual(completed, 3)
        self.assertEqual(outcomes, {"1": "publicada"})
        self.assertEqual([call.args[1] for call in self.reads.call_args_list], ["1"])   # visited Maximo
        worker.verify_identity.assert_called_once()                                      # identity verified
        self.assertEqual(db.get_fault_description("1"), "avería 1")
        self.assertEqual(self.shared_fields(cache, "averias")["fault"]["text"], "avería 1")
        self.assertEqual(set(self.shared_fields(cache, "averias")), {"fault", "detail"})
        self.assertEqual(self.shared_fields(cache, "estados")["status"]["text"], "APPR")
        # The shared record of the OT (aporte) follows, exactly as for the background task.
        record = json.loads((self.primary / "catalogo/aportes/1.json").read_text(encoding="utf-8"))
        self.assertEqual(record["fields"]["Seguimiento"]["value"], "APPR")
        self.assertEqual(self.pending(), [])

    def test_a_newer_observation_of_another_client_is_not_overwritten(self):
        cache = self.open_real()
        identity = worker.local_identity("1")
        ahead = dict(worker.checked("de otro cliente"),
                     observed_at=(datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat())
        cache.publish("averias", "1", identity, {"fault": ahead})
        completed, outcomes = self.run_manual(cache=cache)
        self.assertEqual(self.shared_fields(cache, "averias")["fault"]["text"], "de otro cliente")
        self.assertEqual(self.shared_fields(cache, "averias")["detail"]["text"], "detalle 1")
        self.assertEqual(db.get_fault_description("1"), "avería 1")     # the local read is kept

    def test_a_reservation_held_by_another_client_keeps_the_local_result_and_queues_it(self):
        cache = self.open_real()
        with cache.reserve(("averias", "estados"), "1"):
            completed, outcomes = self.run_manual(cache=cache)
        self.assertEqual(outcomes, {"1": "reservada"})
        self.assertEqual(db.get_fault_description("1"), "avería 1")
        self.assertEqual(self.shared_fields(cache, "averias"), {})
        self.assertTrue({"informacion:1:fault", "informacion:1:detail"} <= set(self.pending()))
        from shared_history import flush_information
        flush_information(cache)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.shared_fields(cache, "averias")["fault"]["text"], "avería 1")

    def test_without_any_folder_it_reads_directly_and_queues_the_publication(self):
        take_down(self.primary)
        take_down(self.backup)
        completed, outcomes = self.run_manual(ots=("1", "2"))
        self.assertEqual(completed, 6)
        self.assertEqual(outcomes, {"1": "en cola", "2": "en cola"})
        self.assertEqual(db.get_fault_description("2"), "avería 2")
        self.assertTrue({"informacion:2:fault", "informacion:2:status"} <= set(self.pending()))
        bring_up(self.backup)
        cache = self.open_real()
        from shared_history import flush_information
        flush_information(cache)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.shared_fields(cache, "estados", "2")["status"]["text"], "APPR")

    def test_busy_coordination_does_not_postpone_a_manual_read(self):
        with patch.object(worker, "open_cache", side_effect=CacheBusy("ocupado")):
            outcomes = {}
            completed = updater.read_workorder_information("off", force_ots=["1"], outcomes=outcomes)
        self.assertEqual((completed, outcomes), (3, {"1": "en cola"}))

    def test_an_ot_without_serial_is_read_and_saved_but_never_shared(self):
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            conn.execute('UPDATE maximo SET "Nº_de_serie"=NULL WHERE OT=?', ("1",))
            conn.commit()
        cache = self.open_real()
        completed, outcomes = self.run_manual(cache=cache)
        self.assertEqual((completed, outcomes), (3, {"1": "leída"}))
        self.assertEqual(db.get_fault_description("1"), "avería 1")
        self.assertEqual(self.pending(), [])
        self.assertFalse((self.primary / "datos/maximo-indra/LAB-BAD/averias/1.json").exists())

    def test_a_form_that_does_not_match_is_discarded_and_reported(self):
        worker.verify_identity.side_effect = ValueError("otra ficha")
        completed, outcomes = self.run_manual(cache=self.open_real())
        self.assertEqual((completed, outcomes), (0, {"1": "sin leer"}))
        self.assertEqual(db.get_fault_description("1"), "")
        self.assertEqual(self.pending(), [])

    def test_a_folder_dropping_during_a_manual_batch_is_followed(self):
        cache = self.open_real()
        real = worker.cached_information

        def flaky(cache_, item, identity, can_query, **options):
            if item.ot == "2":
                raise FileNotFoundError("carpeta desconectada")
            return real(cache_, item, identity, can_query, **options)

        with patch.object(worker, "cached_information", side_effect=flaky), \
             patch.object(worker, "open_cache", side_effect=[cache, CacheUnavailable("todo caído")]):
            outcomes = {}
            updater.read_workorder_information("off", force_ots=["1", "2", "3"], outcomes=outcomes)
        self.assertEqual(outcomes, {"1": "publicada", "2": "en cola", "3": "en cola"})   # 2 is retried directly
        self.assertEqual(db.get_fault_description("3"), "avería 3")
        self.assertEqual(self.shared_fields(cache, "averias")["fault"]["text"], "avería 1")

    def test_manual_visits_are_not_limited_by_the_background_budget(self):
        completed, outcomes = self.run_manual(ots=("1", "2", "3", "4"), cache=self.open_real(), limit=1)
        self.assertEqual(len(self.reads.call_args_list), 4)
        self.assertEqual(set(outcomes.values()), {"publicada"})

    def test_the_visible_summary_says_what_happened_to_each_shared_record(self):
        started = datetime.now().replace(microsecond=0) - timedelta(seconds=1)
        completed, outcomes = self.run_manual(ots=("1",), cache=self.open_real())
        text = " ".join(db.status_read_results(["1"], started.isoformat(), outcomes))
        self.assertIn("APPR", text)
        self.assertIn("ficha compartida actualizada", text)
        outcomes["1"] = "reservada"
        self.assertIn("reservada por otro cliente", " ".join(db.status_read_results(["1"], started.isoformat(), outcomes)))
        self.assertNotIn("·", " ".join(db.status_read_results(["1"], started.isoformat())).split("→")[-1])

    # --- review round: what "publicada" really means, retry before reading, error scope ----------

    def publish_ahead(self, cache, kind, fields, seconds=30):
        identity = worker.local_identity("1")
        ahead = {name: dict(worker.checked(text), observed_at=(datetime.now(timezone.utc)
                                                              + timedelta(seconds=seconds)).isoformat())
                 for name, text in fields.items()}
        cache.publish(kind, "1", identity, ahead)

    def test_everything_already_newer_in_the_shared_record_is_reported_not_published(self):
        cache = self.open_real()
        self.publish_ahead(cache, "averias", {"fault": "otro", "detail": "otro"})
        self.publish_ahead(cache, "estados", {"status": "CLOSE"})
        before = {kind: (self.primary / f"datos/maximo-indra/LAB-BAD/{kind}/1.json").read_bytes()
                  for kind in ("averias", "estados")}
        completed, outcomes = self.run_manual(cache=cache)
        self.assertEqual(outcomes, {"1": "más reciente"})
        self.assertEqual(db.get_fault_description("1"), "avería 1")                 # the local read is kept
        for kind, content in before.items():
            self.assertEqual((self.primary / f"datos/maximo-indra/LAB-BAD/{kind}/1.json").read_bytes(), content)
        text = " ".join(db.status_read_results(["1"], "2000-01-01T00:00:00", outcomes))
        self.assertIn("ya tenía una lectura más reciente", text)

    def test_some_fields_newer_is_a_partial_publication(self):
        cache = self.open_real()
        self.publish_ahead(cache, "averias", {"fault": "otro"})
        completed, outcomes = self.run_manual(cache=cache)
        self.assertEqual(outcomes, {"1": "parcial"})
        fields = self.shared_fields(cache, "averias")
        self.assertEqual((fields["fault"]["text"], fields["detail"]["text"]), ("otro", "detalle 1"))
        self.assertEqual(self.shared_fields(cache, "estados")["status"]["text"], "APPR")

    def test_a_shared_record_of_another_identity_is_reported_and_never_queued(self):
        cache = self.open_real()
        cache.publish("averias", "1", {"serial": "OTRO", "site": "LAB-BAD"}, {"fault": worker.checked("ajeno")})
        path = self.primary / "datos/maximo-indra/LAB-BAD/averias/1.json"
        before = path.read_bytes()
        with self.assertLogs(level="WARNING") as logs:
            completed, outcomes = self.run_manual(cache=cache)
        self.assertEqual(outcomes, {"1": "otra identidad"})
        self.assertTrue(any("otra identidad" in r.getMessage() for r in logs.records))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(db.get_fault_description("1"), "avería 1")
        self.assertEqual(self.pending(), [])                                         # no retry loop
        from shared_history import flush_information
        flush_information(cache)
        self.assertEqual(path.read_bytes(), before)
        self.assertIn("otra identidad", " ".join(db.status_read_results(["1"], "2000-01-01T00:00:00", outcomes)))

    def test_a_folder_failure_before_reading_retries_the_same_ot_directly(self):
        cache = self.open_real()
        real = SharedCache.reserve
        calls = []

        def broken_reserve(self_, kind, ot):
            calls.append(ot)
            if len(calls) == 1:
                raise FileNotFoundError("carpeta desconectada")
            return real(self_, kind, ot)

        with patch.object(SharedCache, "reserve", broken_reserve), \
             patch.object(worker, "open_cache", side_effect=[cache, CacheUnavailable("todo caído")]):
            outcomes = {}
            updater.read_workorder_information("off", force_ots=["1"], outcomes=outcomes)
        self.assertEqual(outcomes, {"1": "en cola"})
        self.assertEqual(db.get_fault_description("1"), "avería 1")
        self.assertEqual(len(self.reads.call_args_list), 1)
        self.assertEqual(calls, ["1"])                                               # not retried against the dead folder

    def test_a_folder_failure_before_reading_follows_a_surviving_folder(self):
        cache = self.open_real()
        real = SharedCache.reserve
        calls = []

        def broken_reserve(self_, kind, ot):
            calls.append(ot)
            if len(calls) == 1:
                raise FileNotFoundError("carpeta desconectada")
            return real(self_, kind, ot)

        with patch.object(SharedCache, "reserve", broken_reserve), \
             patch.object(worker, "open_cache", side_effect=[cache, cache]):
            outcomes = {}
            updater.read_workorder_information("off", force_ots=["1", "2"], outcomes=outcomes)
        self.assertEqual(outcomes, {"1": "publicada", "2": "publicada"})
        self.assertEqual(sorted(call.args[1] for call in self.reads.call_args_list), ["1", "2"])
        self.assertEqual(calls, ["1", "2", "1"])        # the retry goes to the end of the batch

    def test_a_retried_ot_is_attempted_only_once_more(self):
        cache = self.open_real()
        with patch.object(SharedCache, "reserve", side_effect=FileNotFoundError("siempre")), \
             patch.object(worker, "open_cache", side_effect=[cache, cache, cache, cache]):
            outcomes = {}
            updater.read_workorder_information("off", force_ots=["1"], outcomes=outcomes)
        self.assertEqual(outcomes, {"1": "sin leer"})

    def test_browser_and_maximo_oserrors_still_propagate(self):
        for manual in (True, False):
            with self.subTest(manual=manual):
                cache = self.open_real()
                kwargs = dict(force_ots=["1"]) if manual else dict(limit=1)
                with patch.object(worker, "open_cache", return_value=cache), \
                     patch.object(updater._InformationSession, "visit", side_effect=OSError("red de Maximo")):
                    with self.assertRaises(OSError):
                        updater.read_workorder_information("full", **kwargs)

    def test_a_future_change_date_is_never_published(self):
        import shared_history
        future = (datetime.now() + timedelta(days=2)).isoformat()
        past = (datetime.now() - timedelta(days=2)).isoformat()
        for moment, kept in ((future, False), (past, True)):
            with self.subTest(moment=moment):
                with closing(sqlite3.connect(self.fixture.path)) as conn:
                    conn.execute("UPDATE maximo SET Seguimiento='CLOSE', Ultima_comprobacion_estado=?, "
                                 "Fecha_cambio_estado=? WHERE OT='1'", (datetime.now().isoformat(), moment))
                    conn.commit()
                with closing(db.get_connection()) as conn:
                    status = shared_history._local_information(conn, "1", {"status"})["status"]
                self.assertEqual("changed_at" in status, kept)
