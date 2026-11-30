"""Local SAT links stay independent of imported data and fault enrichment."""
import tests
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch
import db
from tests import test_filters as fixtures
from warehouse import WarehouseItem, WarehouseResult
from warehouse_recovery import RecoveryStore
from warehouse_ui import WarehouseThread


class InternalSatStorageTests(TestCase):
    def setUp(self):
        self.fixture=fixtures.FilterTests('runTest');self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def save(self,child='900001',operation='op-1',**kwargs):
        return db.apply_warehouse_status('1','SAT INT',generated_sat_ot=child,
            sat_laboratory='LAB-ARA',operation_id=operation,**kwargs)

    def test_link_and_tracking_are_saved_idempotently_without_touching_faults(self):
        db.apply_fault_description('1','Avería original',force=True)
        self.assertTrue(self.save(checked_at='2026-11-30T10:00:00'))
        self.assertTrue(self.save(checked_at='2026-11-30T11:00:00'))
        db.init_db()
        links=db.get_internal_sat_orders('1')
        self.assertEqual(len(links),1)
        self.assertEqual(links[0]['generated_ot'],'900001')
        self.assertEqual(links[0]['laboratory'],'LAB-ARA')
        self.assertEqual(links[0]['confirmed_at'],'2026-11-30T10:00:00')
        self.assertEqual(db.get_fault_description('1'),'Avería original')

    def test_link_survives_import_and_multiple_workshop_orders_are_kept(self):
        import pandas as pd
        self.save()
        self.save('900002','op-2')
        db.update_database_from_df(pd.DataFrame([
            ('1','Descripción actualizada','001','2026-01-01','TMB','REP','CLOSE','LAB')]))
        self.assertEqual({r['generated_ot'] for r in db.get_internal_sat_orders('1')},{'900001','900002'})
        with closing(sqlite3.connect(self.fixture.path)) as conn, conn:
            self.assertEqual(conn.execute("SELECT Seguimiento FROM maximo WHERE OT='1'").fetchone()[0],'CLOSE')

    def test_conflicting_operation_rolls_back_tracking_and_keeps_original_link(self):
        self.save()
        db.apply_warehouse_status('1','CLOSE')
        with self.assertRaises(RuntimeError):
            self.save('900002')
        with closing(sqlite3.connect(self.fixture.path)) as conn, conn:
            self.assertEqual(conn.execute("SELECT Seguimiento FROM maximo WHERE OT='1'").fetchone()[0],'CLOSE')
        self.assertEqual(db.get_internal_sat_orders('1')[0]['generated_ot'],'900001')

    def test_missing_source_and_invalid_identifiers_do_not_create_links(self):
        self.assertFalse(db.apply_warehouse_status('missing','SAT INT',generated_sat_ot='900001',
                                                  sat_laboratory='LAB-ARA',operation_id='op-1'))
        for child in ('1','', 'not-an-order'):
            with self.assertRaises(ValueError):self.save(child)
        self.assertEqual(db.get_internal_sat_orders(),[])

    def test_existing_verified_report_is_recovered_once_without_overwriting_newer_tracking(self):
        folder=Path(self.fixture.temp_path)/'logs';reports=folder/'almacen-operaciones';reports.mkdir(parents=True)
        (reports/'previous-result.json').write_text(json.dumps({'action':'receive_sat_internal','results':[
            {'item':{'ot':'1'},'status':'success','verified_status':'ISSUE',
             'generated_sat_ot':'900010','sat_laboratory':'LAB-ARA','operation_id':'previous'},
            {'item':{'ot':'2'},'status':'uncertain','verified_status':'',
             'generated_sat_ot':'900020','sat_laboratory':'LAB-BAD','operation_id':'uncertain'},
        ]}),encoding='utf-8')
        with closing(sqlite3.connect(self.fixture.path)) as conn, conn:
            conn.execute('DROP TABLE internal_sat_orders')
            conn.execute("DELETE FROM client_migrations WHERE name='internal_sat_orders_v1'")
        with patch('db.LOG_DIR',folder):db.init_db()
        self.assertEqual(db.get_internal_sat_orders('1')[0]['generated_ot'],'900010')
        self.assertEqual(db.get_internal_sat_orders('2'),[])
        with closing(sqlite3.connect(self.fixture.path)) as conn, conn:
            self.assertEqual(conn.execute("SELECT Seguimiento FROM maximo WHERE OT='1'").fetchone()[0],'EN TALLER')

    def test_worker_atomically_saves_child_before_completing_recovery(self):
        folder=Path(self.fixture.temp_path)/'worker'
        worker=WarehouseThread([WarehouseItem('1')],'receive_sat_internal',folder/'batch-events.jsonl')
        completed=[];worker.completed.connect(completed.append)
        def run(items,action,**kwargs):
            store=kwargs['recovery_store']
            record=store.begin(items[0],action,{'Activo':'A','Nº de serie':'001','Planta':'LAB'},'WAPPR',
                               verified_status='ISSUE')
            store.update(record,'verified',generated_sat_ot='900001',sat_laboratory='LAB-ARA')
            result=WarehouseResult(items[0],status='success',verified_status='ISSUE',
                operation_id=record['operation_id'],generated_sat_ot='900001',sat_laboratory='LAB-ARA')
            kwargs['progress'](0,result)
            return (result,)
        with patch('warehouse_transport.run_live',side_effect=run):worker.run()
        self.assertTrue(completed[0][0].local_status_saved)
        self.assertEqual(db.get_internal_sat_orders('1')[0]['generated_ot'],'900001')
        self.assertFalse(RecoveryStore(folder).pending())


class InternalSatListTests(TestCase):
    def setUp(self):
        self.fixture=fixtures.FilterTests('runTest');self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_distinct_link_icon_in_tracking_survives_theme_refresh_and_opens_local_details(self):
        from ui_qt import SAT_ORDERS_ROLE
        from PySide6.QtWidgets import QStyle
        db.apply_warehouse_status('1','SAT INT',generated_sat_ot='900001',
                                  sat_laboratory='LAB-ARA',operation_id='op-1')
        with self.fixture.qt_window() as (window,_):
            window.refresh_table()
            row=next(r for r in range(window.table.rowCount()) if window.table.item(r,1).text()=='1')
            cell=window.table.item(row,7)
            self.assertEqual(cell.text(),'SAT INT')
            self.assertEqual(cell.data(SAT_ORDERS_ROLE)[0]['generated_ot'],'900001')
            self.assertIn('900001',cell.toolTip())
            self.assertIn('guardado por MD',cell.toolTip())
            self.assertFalse(cell.icon().isNull())
            info=window.style().standardIcon(QStyle.SP_MessageBoxInformation).pixmap(20,20).toImage()
            self.assertNotEqual(cell.icon().pixmap(20,20).toImage(),info)
            window._table_palette=None;window._refresh_table_colors()
            self.assertIn('900001',cell.toolTip())
            with patch.object(window,'show_internal_sat_orders') as show, \
                    patch.object(window,'open_ot_for_row') as browser:
                window.open_table_cell(row,7)
            show.assert_called_once_with('1');browser.assert_not_called()

    def test_link_popup_uses_local_data_and_exposes_exact_child_for_copy(self):
        db.apply_warehouse_status('1','SAT INT',generated_sat_ot='900001',
                                  sat_laboratory='LAB-ARA',operation_id='op-1')
        with self.fixture.qt_window() as (window,_):
            with patch('result_details.ResultDetailsDialog') as popup:
                window.show_internal_sat_orders('1')
            self.assertEqual(popup.call_args.kwargs['sat_ot'],'900001')
            self.assertIn('LAB-ARA',popup.call_args.args[1])
            self.assertIn('OT de origen: 1',popup.call_args.args[1])
            popup.return_value.exec.assert_called_once()
