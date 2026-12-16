"""MD-INFO-07 (B): what a client learns is applied to the shared folder, and another client can use it.

T0: temporary folders play the shared route; synthetic data; Maximo and the browser are mocked.
"""
import tests
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from unittest.mock import patch

import db
import shared_updater as worker
import updater
from shared_cache import CacheUnavailable
from shared_history import stamp, sync_contributions
import shared_workflow
from shared_workflow import sync_states
from tests.test_shared_failover import DirectFixture


def iso(delta):
    return (datetime.now(timezone.utc) + delta).isoformat()


class SharedEnrichmentTests(DirectFixture):
    def setUp(self):
        super().setUp()
        old = (datetime.now() - timedelta(days=3)).isoformat(timespec="seconds")
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            # OT 1: active, verified by a direct read days ago, never seen in this client's listing.
            conn.execute("UPDATE maximo SET Seguimiento='APPR', Activo=1, Ultima_vez_visto=NULL, "
                         "Ultima_comprobacion_estado=NULL")
            conn.execute("UPDATE maximo SET Ultima_comprobacion_estado=? WHERE OT='1'", (old,))
            conn.commit()
        self.identity = worker.local_identity("1")

    def shared(self, cache, kind="estados"):
        return (cache.read(kind, "1", self.identity) or {}).get("fields", {})

    def local(self, *columns):
        with closing(db.get_connection()) as conn:
            return conn.execute(f"SELECT {','.join(columns)} FROM maximo WHERE OT='1'").fetchone()

    def publish_old_status(self, cache, text="APPR"):
        old = dict(worker.checked(text), observed_at=iso(timedelta(days=-3)))
        cache.publish("estados", "1", self.identity, {"status": old})
        return old

    def test_manual_check_outside_the_listing_leaves_the_newest_status_observation_shared(self):
        cache = self.open_real()
        old = self.publish_old_status(cache)
        with patch.object(worker, "open_cache", return_value=cache):
            outcomes = {}
            updater.read_workorder_information("off", force_ots=["1"], outcomes=outcomes)
        self.assertEqual(outcomes, {"1": "publicada"})
        status = self.shared(cache)["status"]
        self.assertEqual(status["text"], "APPR")                                      # the text did not change
        self.assertGreater(status["observed_at"], old["observed_at"])                 # the observation did
        self.assertEqual(status["observed_at"], stamp(self.local("Ultima_comprobacion_estado")[0]))
        # The shared record of the OT (aporte) and the state event carry the same observation.
        aporte = json.loads((self.primary / "catalogo/aportes/1.json").read_text(encoding="utf-8"))
        self.assertEqual(aporte["fields"]["Seguimiento"]["observed_at"], status["observed_at"])

    def test_background_check_outside_the_listing_does_the_same(self):
        cache = self.open_real()
        old = self.publish_old_status(cache)
        self.assertEqual([item.ot for item in db.information_candidates("status")], ["1"])
        with patch.object(worker, "open_cache", return_value=cache):
            updater.read_workorder_information("status", limit=5)
        status = self.shared(cache)["status"]
        self.assertGreater(status["observed_at"], old["observed_at"])
        self.assertEqual(status["observed_at"], stamp(self.local("Ultima_comprobacion_estado")[0]))
        aporte = json.loads((self.primary / "catalogo/aportes/1.json").read_text(encoding="utf-8"))
        self.assertEqual(aporte["fields"]["Seguimiento"]["observed_at"], status["observed_at"])

    def only_ot_1_is_pending(self):
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            conn.execute("UPDATE maximo SET Ultima_lectura_averia='2025-01-01', Ultima_lectura_detallada='2025-01-01' "
                         "WHERE OT <> '1'")
            conn.execute("UPDATE maximo SET Ultima_lectura_averia=NULL, Ultima_lectura_detallada=NULL WHERE OT='1'")
            conn.commit()
        self.assertEqual([(i.ot, i.fields) for i in db.information_candidates("full")],
                         [("1", ("status", "fault", "detail"))])

    def test_a_read_adds_the_fault_and_detail_the_shared_record_lacked_and_keeps_its_status(self):
        cache = self.open_real()
        recent = dict(worker.checked("APPR"), observed_at=iso(timedelta(seconds=-5)))
        cache.publish("estados", "1", self.identity, {"status": recent})
        self.assertEqual(self.shared(cache, "averias"), {})
        self.only_ot_1_is_pending()
        with patch.object(worker, "open_cache", return_value=cache):
            updater.read_workorder_information("full", limit=5)
        fields = self.shared(cache, "averias")
        self.assertEqual((fields["fault"]["text"], fields["detail"]["text"]), ("avería 1", "detalle 1"))
        self.assertEqual(db.get_fault_description("1"), "avería 1")

    def test_a_read_never_replaces_a_more_recent_shared_reading(self):
        cache = self.open_real()
        ahead = dict(worker.checked("de otro cliente"), observed_at=iso(timedelta(seconds=30)))
        cache.publish("averias", "1", self.identity, {"fault": ahead})
        self.only_ot_1_is_pending()
        with patch.object(worker, "open_cache", return_value=cache):
            updater.read_workorder_information("full", limit=5)
        fields = self.shared(cache, "averias")
        self.assertEqual(fields["fault"]["text"], "de otro cliente")      # the newer reading survives
        self.assertEqual(fields["detail"]["text"], "detalle 1")           # what the record lacked is added
        self.assertEqual(db.get_fault_description("1"), "de otro cliente")   # and this client adopts it

    @contextmanager
    def another_client(self, **row):
        """A second client: its own database and its own cache identity over the same folders."""
        path = self.root / "second.db"
        serial = self.local("Nº_de_serie")[0]
        columns = {"OT": "1", "Seguimiento": "APPR", "Planta": "LAB-BAD", "Nº_de_serie": serial, **row}
        with patch.object(db, "get_connection", side_effect=lambda: sqlite3.connect(path)):
            db.init_db()
            with closing(db.get_connection()) as conn, conn:
                conn.execute(f"INSERT INTO maximo ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                             list(columns.values()))
            yield self.second_cache()

    def second_cache(self):
        from shared_cache import SharedCache
        route = self.route()
        cache = SharedCache(route.resolve(), self.root / "client2")
        cache.route = route
        return cache

    def read_outside_listing(self):
        cache = self.open_real()
        self.publish_old_status(cache)
        with patch("shared_workflow.shared_root", return_value=str(self.primary)), \
             patch.object(worker, "open_cache", return_value=cache):
            updater.read_workorder_information("off", force_ots=["1"])
            sync_states(cache)
        return stamp(self.local("Ultima_comprobacion_estado")[0])

    def test_another_client_with_an_unknown_row_imports_the_check_and_can_show_it(self):
        observed = self.read_outside_listing()
        with self.another_client(Activo=None) as second:
            sync_contributions(second)
            with closing(db.get_connection()) as conn:
                checked, seen = conn.execute(
                    "SELECT Ultima_comprobacion_estado, Ultima_vez_visto FROM maximo WHERE OT='1'").fetchone()
            self.assertEqual(stamp(checked), observed)       # Ultima_comprobacion_estado arrives
            self.assertIsNone(seen)                          # and the listing date is not invented
            flag = db.fetch_data("", "OT", None, include_sync=True, include_check=True, include_outside=True)[0][-1]
            self.assertEqual(flag, 1)                         # (a): the cell shows the check

    def test_another_client_with_a_listed_row_imports_it_through_the_state_event(self):
        observed = self.read_outside_listing()
        event = json.loads((self.primary / "cambios-estado/1.json").read_text(encoding="utf-8"))
        self.assertEqual((event["status"], stamp(event["observed_at"])), ("APPR", observed))
        listed = (datetime.now() - timedelta(days=5)).isoformat(timespec="seconds")
        with self.another_client(Activo=1, Ultima_vez_visto=listed) as second:
            shared_workflow._seen_events.clear()   # the memo belongs to one client process
            sync_states(second)
            with closing(db.get_connection()) as conn:
                checked, seen, active = conn.execute(
                    "SELECT Ultima_comprobacion_estado, Ultima_vez_visto, Activo FROM maximo WHERE OT='1'").fetchone()
            self.assertEqual(stamp(checked), observed)
            self.assertEqual((seen, active), (listed, 1))     # the listing date stays; presence is not touched
            flag = db.fetch_data("", "OT", None, include_sync=True, include_check=True, include_outside=True)[0][-1]
            self.assertEqual(flag, 1)                         # (b)
