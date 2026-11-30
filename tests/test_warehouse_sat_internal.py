"""Native dialog contract exercised offline; never connects to Maximo."""
import tests
import os
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import Mock
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.edge.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from warehouse_transport import WarehouseSession
from warehouse_sat_internal import generated_order, validate_laboratory


class EvidenceTests(TestCase):
    def test_only_explicit_success_with_one_generated_order_is_accepted(self):
        self.assertEqual(generated_order('BMXZZ7123I - Se ha generado la OT 900001 para el Taller.'),'900001')
        for message in ('BMXAA9999E - Error', 'Se ha generado la OT 900001',
                        'BMXZZ7123I - Se ha generado la OT 900001. Se ha generado la OT 900002.'):
            with self.assertRaises(RuntimeError):
                generated_order(message)

    def test_destination_has_no_implicit_default(self):
        for value in ('',None,'LAB','LAB-TOOLONG'):
            with self.assertRaises(ValueError):
                validate_laboratory(value)
        self.assertEqual(validate_laboratory(' lab-ara '),'LAB-ARA')


@skipUnless(os.environ.get('MAXIMO_BROWSER_TESTS') == '1', 'Offline Edge tests are opt-in')
class InternalSatBrowserTests(TestCase):
    @classmethod
    def setUpClass(cls):
        options=Options();options.add_argument('--headless=new')
        cls.driver=webdriver.Edge(options=options)

    @classmethod
    def tearDownClass(cls):
        cls.driver.quit()

    def setUp(self):
        self.url=(Path(__file__).parent/'fixtures'/'warehouse_sat_internal.html').resolve().as_uri()
        self.driver.get(self.url)
        self.session=WarehouseSession.__new__(WarehouseSession)
        self.session.driver=self.driver
        reader=self.session.reader=Mock()
        def wait(condition, description):
            self.assertEqual(self.driver.current_url,self.url)
            return WebDriverWait(self.driver,3).until(condition,description)
        reader.wait.side_effect=wait
        reader.dialogs.side_effect=lambda: [d for d in self.driver.find_elements(By.CSS_SELECTOR,'[role=dialog]')
                                           if d.is_displayed()]
        reader.response_sequence.side_effect=lambda:self.driver.execute_script('return responses')
        self.session.check=Mock()

    def test_native_lookup_all_pages_editor_and_creation_acknowledgement(self):
        captured=[];before=Mock()
        def on_created(evidence):
            self.assertEqual(self.driver.execute_script('return acknowledgements'),0)
            captured.append(evidence)
        result=self.session.sat_details('receive_sat_internal','Envío de prueba','WAPPR',{},before,
                                        laboratory='LAB-ARA',on_created=on_created)
        self.assertEqual(result['generated_sat_ot'],'900001')
        self.assertEqual(result['sat_laboratory'],'LAB-ARA')
        self.assertEqual(len(result['sat_laboratories']),7)
        self.assertEqual(captured,[result])
        self.assertEqual(self.driver.execute_script('return [laboratory,details,submissions,acknowledgements,status]'),
                         ['LAB-ARA','Envío de prueba',1,1,'ISSUE'])
        before.assert_called_once()

    def test_unavailable_destination_never_sends(self):
        before=Mock()
        with self.assertRaisesRegex(RuntimeError,'no está disponible'):
            self.session.sat_details('receive_sat_internal','','WAPPR',{},before,laboratory='LAB-XYZ')
        self.assertEqual(self.driver.execute_script('return submissions'),0)
        before.assert_not_called()

    def test_unexpected_message_is_not_acknowledged_or_claimed_as_success(self):
        self.driver.execute_script("message='BMXAA9999E - Operación rechazada'")
        callback=Mock()
        with self.assertRaisesRegex(RuntimeError,'no confirmó'):
            self.session.sat_details('receive_sat_internal','','WAPPR',{},Mock(),laboratory='LAB-VLC',
                                     on_created=callback)
        callback.assert_not_called()
        self.assertEqual(self.driver.execute_script('return [submissions,acknowledgements]'),[1,0])

    def test_failed_evidence_save_keeps_native_confirmation_open(self):
        callback=Mock(side_effect=OSError('Disk unavailable'))
        with self.assertRaises(OSError):
            self.session.sat_details('receive_sat_internal','','WAPPR',{},Mock(),laboratory='LAB-RMAD',
                                     on_created=callback)
        self.assertEqual(self.driver.execute_script('return [submissions,acknowledgements]'),[1,0])
