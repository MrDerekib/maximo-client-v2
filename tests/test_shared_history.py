import tests
from contextlib import closing
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch
import pandas as pd
import db
from shared_cache import SharedCache
from shared_history import consolidate, import_catalogue, publish_catalogue, read_catalogue, seed_readings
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
