"""Explicit warehouse recovery against an in-memory server. Never touches Maximo."""
import tests
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock
from tests.test_support import temporary_directory
from tests.test_warehouse_recovery import FakeServer
from warehouse import WarehouseItem, WarehouseResult
from warehouse_recovery import RecoveryStore, warehouse_retry_allowed
from warehouse_transport import run_live, retry_warehouse, reverify_pending


class WarehouseRetryTests(TestCase):
    def setUp(self):
        temp=temporary_directory();self.folder=Path(temp.__enter__())
        self.addCleanup(temp.__exit__,None,None,None)
        self.store=RecoveryStore(self.folder)

    def items(self, server):
        return tuple(WarehouseItem(ot,serial='SERIAL-'+ot) for ot in server.states)

    def start(self,server,**kwargs):
        return run_live(self.items(server),server.action,session_factory=server.session,
                        recovery_store=self.store,auto_recheck=False,**kwargs)

    def retry(self,server,previous,**kwargs):
        return retry_warehouse(self.items(server),server.action,records=self.store.pending(),
                               previous_results=previous,session_factory=server.session,
                               recovery_store=self.store,**kwargs)

    def test_resume_internal_sat_form_after_lost_first_accept_preserves_original_fields(self):
        server=FakeServer(action='receive_sat_internal',states={'1':'WAPPR'})
        server.lost_sat.add('1')
        original=self.start(server,details={'1':'Envío original'},sat_laboratory='LAB-ARA')
        pending=self.store.get('1')
        self.assertTrue(pending['confirmation_attempted'])
        self.assertFalse(pending['details_attempted'])
        self.assertTrue(warehouse_retry_allowed(pending))
        server.lost_sat.clear()
        result,=self.retry(server,original,details={'1':'No debe sustituir el texto'},sat_laboratory='LAB-VLC')
        self.assertEqual(result.status,'success')
        self.assertEqual(result.generated_sat_ot,'900001')
        self.assertEqual(result.sat_laboratory,'LAB-ARA')
        self.assertEqual(server.details_sent['1'],1)
        calls=[s.sat_details.call_args for s in server.sessions if s.sat_details.called]
        self.assertEqual(calls[-1].args[1],'Envío original')
        self.assertEqual(calls[-1].kwargs['laboratory'],'LAB-ARA')
        self.assertEqual(self.store.get('1')['operation_id'],pending['operation_id'])
        self.assertEqual(self.store.get('1')['retry_count'],1)

    def test_route_timeout_before_final_confirmation_can_resume_dispatch(self):
        server=FakeServer();server.route_failure.add('1')
        previous=self.start(server)
        self.assertFalse(self.store.get('1')['confirmation_attempted'])
        server.route_failure.clear()
        result,=self.retry(server,previous)
        self.assertEqual(result.status,'success')
        self.assertEqual(server.sent['1'],1)

    def test_final_timeout_checks_success_without_repeating_dispatch(self):
        server=FakeServer();server.lost.add('1')
        previous=self.start(server)
        result,=self.retry(server,previous)
        self.assertEqual(result.status,'success')
        self.assertEqual(server.sent['1'],1)
        self.assertEqual(server.routed['1'],1)

    def test_possible_sat_final_submission_is_never_repeated_even_if_state_has_not_advanced(self):
        server=FakeServer(action='receive_sat_external',states={'1':'WAPPR'})
        server.lost_details.add('1')
        previous=self.start(server,details={'1':'Texto'})
        server.states['1']='WAPPR';server.history['1']=0
        result,=self.retry(server,previous)
        self.assertEqual(result.status,'uncertain')
        self.assertEqual(server.details_sent['1'],1)
        self.assertEqual(server.sent['1'],1)

    def test_history_change_blocks_resuming_an_incomplete_sat_form(self):
        server=FakeServer(action='receive_sat_external',states={'1':'WAPPR'})
        server.lost_sat.add('1');previous=self.start(server)
        server.lost_sat.clear();server.history['1']=1
        result,=self.retry(server,previous)
        self.assertNotEqual(result.status,'success')
        self.assertIn('historial SAT cambió',result.detail)
        self.assertEqual(server.sent['1'],1)
        self.assertFalse(server.details_sent)

    def test_identity_change_blocks_resuming_before_any_new_route(self):
        server=FakeServer();server.route_failure.add('1');previous=self.start(server)
        server.route_failure.clear();server.identity_changed.add('1')
        result,=self.retry(server,previous)
        self.assertNotEqual(result.status,'success')
        self.assertFalse(server.sent)
        self.assertEqual(server.routed['1'],1)

    def test_batch_preserves_saved_successes_recovers_failed_and_processes_unstarted_rows(self):
        from threading import Event
        server=FakeServer(states={'1':'ISSUE','2':'ISSUE','3':'ISSUE'})
        server.route_failure.add('2')
        stop=Event()
        def progress(index,result):
            if index==1 and result.status=='uncertain':stop.set()
        initial=self.start(server,stop=stop,progress=progress)
        first=initial[0]
        self.store.complete(self.store.get('1'))
        self.assertEqual(initial[2].status,'stopped')
        self.assertIsNone(self.store.get('3'))
        previous=[WarehouseResult(first.item,status='success',verified_status='CLOSE',local_status_saved=True),
                  initial[1],initial[2]]
        server.route_failure.clear()
        results=self.retry(server,previous)
        self.assertEqual([r.status for r in results],['success','success','success'])
        self.assertEqual(results[0],previous[0])
        self.assertEqual([server.sent[str(i)] for i in (1,2,3)],[1,1,1])

    def test_legacy_record_without_original_request_only_checks_and_never_resumes(self):
        server=FakeServer();server.route_failure.add('1');previous=self.start(server)
        record=self.store.get('1')
        self.store.update(record,record['phase'],reviewed_request=None)
        server.route_failure.clear()
        result,=self.retry(server,previous)
        self.assertEqual(result.status,'uncertain')
        self.assertFalse(server.sent)
        self.assertEqual(server.routed['1'],1)

    def test_changed_original_fields_are_rejected_by_resume_transport(self):
        server=FakeServer(action='receive_sat_internal',states={'1':'WAPPR'})
        server.lost_sat.add('1');self.start(server,sat_laboratory='LAB-ARA')
        record=self.store.get('1')
        result,=run_live(self.items(server),server.action,sat_laboratory='LAB-VLC',
                        warehouse_retries={'1':record['operation_id']},recovery_store=self.store,
                        session_factory=server.session,auto_recheck=False)
        self.assertNotEqual(result.status,'success')
        self.assertEqual(server.sent['1'],1)
        self.assertFalse(server.details_sent)

    def test_automatic_recheck_does_not_resume_a_pending_sat_form(self):
        server=FakeServer(action='receive_sat_external',states={'1':'WAPPR'})
        server.lost_sat.add('1');self.start(server)
        server.lost_sat.clear()
        result,=reverify_pending(self.store.pending(),recovery_store=self.store,session_factory=server.session)
        self.assertEqual(result.status,'uncertain')
        self.assertEqual(server.sent['1'],1)
        self.assertFalse(server.details_sent)

    def test_stop_and_stale_attempt_never_submit(self):
        from threading import Event
        server=FakeServer();server.route_failure.add('1');previous=self.start(server)
        stop=Event();stop.set()
        result,=self.retry(server,previous,stop=stop)
        self.assertEqual(result.status,'stopped')
        old=self.store.get('1')
        self.store.update(old,'verified',verified_status='CLOSE');self.store.complete(old)
        forbidden=Mock(side_effect=AssertionError('No browser for stale records'))
        result,=retry_warehouse(self.items(server),server.action,records=[old],previous_results=previous,
                               recovery_store=self.store,session_factory=forbidden)
        self.assertEqual(result.status,'uncertain');forbidden.assert_not_called()
